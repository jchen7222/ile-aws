"""The whole pipeline, as one S3-triggered Lambda.

WHY THIS REPLACED A GATEWAY, TWO WORKFLOWS AND A TOKEN SCHEME. The first
version of this ran on Cloudflare and had to solve a problem it created for
itself: the file lived in one company's object store and the code ran in
another's, so there had to be an upload API, a dispatch call, a short-lived
token, a callback endpoint, and two locks on two doors. All of that was
security for a boundary that only existed because the two halves were in
different clouds.

Put the file and the compute in the same account and the boundary disappears.
An S3 PutObject event IS the trigger. There is no API to authenticate, no
token to mint or expire, no callback to authorise, and no credential anywhere
in the design — the Lambda's execution role is the only permission involved,
and it is scoped to one bucket and four prefixes.

    s3://<bucket>/inbox/<name>.csv        ── PutObject ──▶ this handler
                  state/event_log.jsonl   read, appended, written back
                  results/<run>.csv       the priced sheet
                  runs/<run>.json         what happened, for the page
                  quarantine/<run>.json   why a file was refused

WHAT THIS DOES NOT DO, AND WHY. It does not delete the input. An append-only
ledger whose inputs are deleted cannot be re-derived, and S3 versioning plus a
lifecycle rule is a better answer than a `delete_object` call in the hot path.
The execution role has no DeleteObject permission at all, so the code cannot
change its mind about that later.

IDEMPOTENCE, WHICH MATTERS MORE HERE THAN IT DID BEFORE. S3 event notification
delivery is **at least once**. The same upload can invoke this handler twice,
and a retry after a timeout will. That is the same constraint the courier lane
already has (see tracking/handler.py), and it has the same answer: the event
log dedupes on (event_type, entity_id, payload), so a second invocation
appends nothing. The `order_ref` derived for a sheet with no order numbers is
a hash of the order's own fields for exactly this reason.

THE LEDGER IS READ-MODIFY-WRITE, so two overlapping invocations would each
write a version missing the other's orders. Lambda reserved concurrency of 1
is the fix, declared in the Terraform — not a lock in this file, because a
lock in this file would be a lock this file could get wrong.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

import boto3

BUCKET = os.environ.get("ORDERS_BUCKET", "")
PLATFORM = Path(os.environ.get("PLATFORM_DIR", "/opt/platform"))
DECISIONS = Path(os.environ.get("DECISIONS_FILE", "/opt/decisions/decisions.jsonl"))
RUN_DBT = os.environ.get("RUN_DBT", "true").lower() == "true"
MAX_INPUT = int(os.environ.get("MAX_INPUT_BYTES", "8000000"))

LEDGER_KEY = "state/event_log.jsonl"
INBOX = "inbox/"

# /tmp is the only writable filesystem in a Lambda, and it is sized in the
# Terraform (ephemeral_storage). duckdb and dbt both want real files.
WORK = Path(os.environ.get("WORK_DIR", "/tmp/work"))


class Refused(ValueError):
    """The input is not usable. Recorded in quarantine/, not retried."""


def s3():
    return boto3.client("s3")


# ── S3 helpers ───────────────────────────────────────────────────────────────

def get_bytes(client, bucket, key):
    try:
        return client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except client.exceptions.NoSuchKey:
        return None
    except client.exceptions.ClientError as e:      # pragma: no cover
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise


def put_bytes(client, bucket, key, blob, content_type="application/json"):
    client.put_object(Bucket=bucket, Key=key, Body=blob,
                      ContentType=content_type)


def object_size(client, bucket, key):
    try:
        return client.head_object(Bucket=bucket, Key=key)["ContentLength"]
    except Exception:                                # noqa: BLE001
        return 0


# ── the run record ───────────────────────────────────────────────────────────

def run_id_for(key, etag):
    """A stable id per (object, version).

    The ETag rather than a timestamp, so a duplicate S3 event for the same
    upload produces the SAME run id and overwrites its own record instead of
    creating a second one. Re-uploading a changed file gets a new id because
    its ETag differs."""
    day = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", Path(key).stem)[:40] or "orders"
    tag = re.sub(r"[^0-9a-f]", "", (etag or "").lower())[:10] or "0" * 10
    return f"{day}-{stem}-{tag}"


def write_run(client, bucket, run):
    put_bytes(client, bucket, f"runs/{run['run_id']}.json",
              json.dumps(run, indent=1, ensure_ascii=False).encode())


# ── the pipeline ─────────────────────────────────────────────────────────────

def _env_for(work: Path):
    """Both halves of the platform pointed at one throwaway warehouse under
    /tmp. dbt/profiles/profiles.yml already reads MANIFEST_DB."""
    return {**os.environ,
            "MANIFEST_DATA": str(work / "warehouse"),
            "MANIFEST_DB": str(work / "warehouse" / "manifest.duckdb"),
            "HOME": str(work),          # dbt writes ~/.dbt; /opt is read-only
            "DBT_PROFILES_DIR": str(PLATFORM / "dbt" / "profiles"),
            "PYTHONUTF8": "1"}


def run_step(args, work: Path, cwd: Path, timeout=780):
    """One subprocess, with its output captured.

    A subprocess rather than an import, for the same reason the GitHub runner
    used one: this file must not become a second, subtly different copy of the
    pipeline's orchestration. If the pipeline changes, this keeps calling it
    correctly or fails loudly."""
    return subprocess.run([sys.executable, *args], cwd=cwd,
                          capture_output=True, text=True, timeout=timeout,
                          env=_env_for(work))


def parse_counts(stdout: str):
    """The numbers the run printed, read back. A missing figure becomes an
    absent key rather than a zero — a confident zero is worse than a gap."""
    out = {}
    pats = {
        ("rows", "accepted", "refused"):
            r"(\d+) rows -> (\d+) accepted, (\d+) refused",
        ("placed", "quoted", "rejected"):
            r"(\d+) placed, (\d+) quoted, (\d+) rejected",
        ("events_total", "events_new"):
            r"event_log: (\d+) events \((\d+) new this run\)",
        ("price_observations", "prices_new", "priced_from_book", "needed_a_price"):
            r"prices: (\d+) observations \((\d+) new to the ledger\)"
            r" -> (\d+) of (\d+) orders priced",
    }
    for keys, pat in pats.items():
        m = re.search(pat, stdout)
        if m:
            out.update(dict(zip(keys, (int(g) for g in m.groups()))))
    m = re.search(r"(\d+) LOSS-MAKING", stdout)
    if m:
        out["loss_making"] = int(m.group(1))

    notes = [ln.strip() for ln in stdout.splitlines()
             if ln.strip().startswith(
                 ("refused line", "columns ignored", "DUPLICATE order_ref",
                  "no price column", "nothing new", "LOOK UP"))]
    if notes:
        out["notes"] = notes[:40]
    return out


def conservation(counts):
    """Three invariants, checked before a run is called a success.

    1. `rows == accepted + refused` — exact. Every line of the file became a
       record or a refusal with a reason.
    2. `quoted + rejected <= accepted` — an INEQUALITY, because orders priced
       on an earlier run are recognised as replays and append nothing. A check
       that fires on correct behaviour is a check that gets switched off.
    3. `events_new == placed + quoted + rejected + prices_new` — the exact one
       that survives replays. Both lanes that append in this run are counted;
       leaving the price lane out of the sum is a mistake I made once already.
    """
    bad = []
    if {"rows", "accepted", "refused"} <= counts.keys():
        if counts["rows"] != counts["accepted"] + counts["refused"]:
            bad.append(f"{counts['rows']} rows != {counts['accepted']} accepted "
                       f"+ {counts['refused']} refused")
    if {"accepted", "quoted", "rejected"} <= counts.keys():
        if counts["quoted"] + counts["rejected"] > counts["accepted"]:
            bad.append(f"{counts['quoted']} quoted + {counts['rejected']} "
                       f"rejected exceeds {counts['accepted']} accepted")
    if {"events_new", "placed", "quoted", "rejected"} <= counts.keys():
        want = (counts["placed"] + counts["quoted"] + counts["rejected"]
                + counts.get("prices_new", 0))
        if counts["events_new"] != want:
            bad.append(f"the ledger grew by {counts['events_new']} events but "
                       f"the run reported {want}")
    return bad


# ── the handler ──────────────────────────────────────────────────────────────

def process(client, bucket, key, etag, *, work=None, log=print):
    """One uploaded spreadsheet, end to end. Returns the run record.

    Raises Refused for an input that cannot be used — the caller quarantines
    it and does NOT let Lambda retry, because a malformed CSV will be just as
    malformed the second time and a retry loop on a poison object is how a
    free tier stops being free.
    """
    run_id = run_id_for(key, etag)
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    work = Path(work or (WORK / run_id))
    (work / "warehouse").mkdir(parents=True, exist_ok=True)

    if not (PLATFORM / "ingest" / "run_snapshot.py").exists():
        raise RuntimeError(f"the platform is not at {PLATFORM}")

    # 1. the spreadsheet
    size = object_size(client, bucket, key)
    if size > MAX_INPUT:
        raise Refused(f"{size} bytes is larger than the {MAX_INPUT} limit")
    blob = get_bytes(client, bucket, key)
    if not blob:
        raise Refused("the object is empty or gone")
    digest = hashlib.sha256(blob).hexdigest()
    csv_path = work / "orders.csv"
    csv_path.write_bytes(blob)
    log(f"input: s3://{bucket}/{key} {len(blob)} bytes sha256 {digest[:12]}…")

    # 2. the ledger so far — this is what makes a repeat upload a no-op
    prior = get_bytes(client, bucket, LEDGER_KEY) or b""
    if prior:
        (work / "warehouse" / "event_log.jsonl").write_bytes(prior)
    log(f"ledger: {prior.count(chr(10).encode()) if prior else 0} events carried in")

    # 3. price it
    args = ["-m", "ingest.run_snapshot", "--fixtures", "--source", "orders",
            "--orders-csv", str(csv_path),
            "--results", str(work / "priced.csv")]
    proc = run_step(args, work, PLATFORM)
    log(proc.stdout)
    if proc.returncode != 0:
        # A header that cannot be mapped is the user's file, not our bug, so it
        # is a refusal rather than an error Lambda should retry.
        tail = (proc.stderr or proc.stdout)[-1200:]
        if "CsvHeaderError" in tail or "header is missing" in tail:
            raise Refused(f"the file's columns could not be read: {tail[-400:]}")
        raise RuntimeError(f"pricing exited {proc.returncode}: {tail}")

    counts = parse_counts(proc.stdout)
    bad = conservation(counts)
    if bad:
        raise RuntimeError("conservation check failed: " + "; ".join(bad))

    # 3b. the planner's decisions, baked into the image at a pinned ref. After
    #     the intake, never beside it: both append to the one event log.
    if DECISIONS.exists() and DECISIONS.stat().st_size:
        d = run_step(["-m", "ingest.run_snapshot", "--fixtures",
                      "--source", "decisions", "--decisions", str(DECISIONS)],
                     work, PLATFORM)
        log(d.stdout)
        if d.returncode != 0:
            raise RuntimeError(f"decision ingest exited {d.returncode}: "
                               f"{(d.stderr or d.stdout)[-800:]}")
        counts["decisions"] = sum(
            1 for ln in DECISIONS.read_text().splitlines() if ln.strip())

    # 3c. the models that need more than one lane. dbt `build` runs the tests,
    #     so a broken join fails here rather than being published as a result.
    if RUN_DBT:
        b = subprocess.run(["dbt", "build", "--profiles-dir", "profiles"],
                           cwd=PLATFORM / "dbt", capture_output=True, text=True,
                           timeout=600, env=_env_for(work))
        tail = (b.stdout or "")[-1000:]
        log(tail)
        if b.returncode != 0:
            raise RuntimeError(f"dbt build exited {b.returncode}: {tail}")
        m = re.search(r"PASS=(\d+)\s+WARN=(\d+)\s+ERROR=(\d+)", b.stdout or "")
        if m:
            counts["dbt_pass"], counts["dbt_error"] = (int(m.group(1)),
                                                       int(m.group(3)))

    # 4. the ledger back BEFORE the result. A priced sheet whose event log was
    #    never saved is a quote nobody could reconstruct.
    ledger = work / "warehouse" / "event_log.jsonl"
    if ledger.exists():
        blob_log = ledger.read_bytes()
        # Compared against what is STORED, read fresh at write time — not
        # against the bytes this run happened to receive. The difference is
        # the whole guard: the failure it exists for is a read that came back
        # short or empty, and a guard that trusts that same read is blind to
        # exactly the case it was written for. My first version did that, and
        # the test for it passed for the wrong reason.
        stored = object_size(client, bucket, LEDGER_KEY)
        if len(blob_log) < stored:
            raise RuntimeError(
                f"refusing to shrink the ledger: {stored} -> {len(blob_log)} "
                f"bytes (this run read {len(prior)})")
        put_bytes(client, bucket, f"state/history/{run_id}.jsonl", blob_log,
                  "application/x-ndjson")
        put_bytes(client, bucket, LEDGER_KEY, blob_log, "application/x-ndjson")
        counts["ledger_bytes"] = len(blob_log)

    # 5. the priced sheet
    priced = work / "priced.csv"
    if not priced.exists():
        raise RuntimeError("the pipeline produced no results file")
    put_bytes(client, bucket, f"results/{run_id}.csv", priced.read_bytes(),
              "text/csv; charset=utf-8")

    run = {"run_id": run_id, "status": "done", "input_key": key,
           "input_bytes": len(blob), "sha256": digest,
           "started_at": started,
           "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
           "result_key": f"results/{run_id}.csv", "counts": counts}
    write_run(client, bucket, run)
    log(f"result: s3://{bucket}/results/{run_id}.csv  {json.dumps(counts)}")
    return run


def lambda_handler(event, context):
    """The S3 event integration.

    Returns rather than raises for a refused input. Raising tells Lambda to
    retry, and asynchronous invocations retry twice by default — so a poison
    object would be processed three times and then sit in the DLQ. A file with
    unreadable columns will be just as unreadable on the third attempt, so it
    is recorded in quarantine/ and the invocation succeeds.

    A genuine fault — the platform missing from the image, S3 unreachable, dbt
    broken — DOES raise, because that is worth retrying and worth alarming on.
    """
    client = s3()
    done = []
    for rec in event.get("Records", []):
        s3rec = rec.get("s3", {})
        bucket = s3rec.get("bucket", {}).get("name") or BUCKET
        raw_key = s3rec.get("object", {}).get("key", "")
        # S3 event keys are URL-encoded: a file called "订单 9月.csv" arrives as
        # percent-escapes with + for spaces, and reading it unescaped is a
        # NoSuchKey on a file that is plainly there.
        key = urllib.parse.unquote_plus(raw_key)
        etag = (s3rec.get("object", {}).get("eTag") or "").strip('"')

        # Outside the inbox: not ours. Its own results and ledger writes land
        # here as events too, and this is what stops the loop.
        if not key.startswith(INBOX) or key.endswith("/"):
            print(f"ignoring s3://{bucket}/{key}")
            continue

        run_id = run_id_for(key, etag)
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            try:
                # Inside the inbox but not a CSV: REFUSED, not ignored. The S3
                # notification deliberately has no suffix filter, so that
                # dropping an .xlsx produces a sentence she can act on instead
                # of complete silence and a download that never arrives.
                if not key.lower().endswith((".csv", ".txt")):
                    raise Refused(
                        f"{Path(key).name} is not a CSV — in Excel, "
                        f"File > Save As > CSV UTF-8, then drop that")
                done.append(process(client, bucket, key, etag, work=Path(tmp)))
            except Refused as e:
                print(f"::refused {key}: {e}")
                rec_out = {"run_id": run_id, "status": "refused",
                           "input_key": key, "reason": str(e)[:2000],
                           "finished_at": dt.datetime.now(
                               dt.timezone.utc).isoformat()}
                put_bytes(client, bucket, f"quarantine/{run_id}.json",
                          json.dumps(rec_out, indent=1,
                                     ensure_ascii=False).encode())
                write_run(client, bucket, rec_out)
                done.append(rec_out)
            except Exception as e:                   # noqa: BLE001
                # Record the failure so the page can show it, THEN re-raise so
                # Lambda retries and CloudWatch sees the error.
                write_run(client, bucket, {
                    "run_id": run_id, "status": "failed", "input_key": key,
                    "reason": f"{type(e).__name__}: {e}"[:2000],
                    "finished_at": dt.datetime.now(dt.timezone.utc).isoformat()})
                raise
    return {"runs": done}
