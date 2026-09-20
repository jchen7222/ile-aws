"""The Lambda, run end to end with no AWS account.

moto stands up a real S3 API in process, so this is the actual handler against
actual `boto3` calls, driving the actual pipeline. That is the same trick the
courier lane in supply-chain-event-platform already uses — which is the reason
moving this to AWS was less work than it looks.

What it covers, in rough order of how much it matters:

  * a spreadsheet dropped in inbox/ comes back priced in results/
  * the SAME event delivered twice appends nothing — S3 event delivery is at
    least once, so this is not a hypothetical
  * the ledger accumulates across uploads, and a shrinking write is refused
  * a file with unreadable columns is quarantined, NOT retried
  * the handler never deletes anything
  * a percent-encoded Chinese filename is read, not 404ed

  PLATFORM=/path/to/supply-chain-event-platform python -m pytest tests/ -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

HERE = Path(__file__).resolve().parent
PLATFORM = Path(os.environ.get(
    "PLATFORM", "/tmp/repos/supply-chain-event-platform")).resolve()
DECISIONS = Path("/tmp/decisions.jsonl")
BUCKET = "ile-orders-test"

sys.path.insert(0, str(HERE.parent / "handler"))

pytestmark = pytest.mark.skipif(
    not (PLATFORM / "ingest" / "run_snapshot.py").exists(),
    reason=f"no platform checkout at {PLATFORM}")


@pytest.fixture
def mod(tmp_path, monkeypatch):
    """The handler module, with the image's paths pointed at the checkout."""
    monkeypatch.setenv("PLATFORM_DIR", str(PLATFORM))
    # Off by default, like RUN_DBT. With the planner's 80 decisions appending
    # in every test the ledger was 80 events larger everywhere, which masked
    # the shrink guard entirely — a small sheet still produced a bigger log.
    monkeypatch.setenv("DECISIONS_FILE", "/nonexistent/decisions.jsonl")
    monkeypatch.setenv("ORDERS_BUCKET", BUCKET)
    monkeypatch.setenv("RUN_DBT", "false")      # one test turns it on
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    for name in list(sys.modules):
        if name == "price_orders":
            del sys.modules[name]
    import price_orders
    return price_orders


@pytest.fixture
def bucket():
    with mock_aws():
        c = boto3.client("s3", region_name="us-east-1")
        c.create_bucket(Bucket=BUCKET)
        yield c


def sheet(name="orders_no_price.csv"):
    return (PLATFORM / "fixtures" / name).read_bytes()


def upload(client, key, blob):
    r = client.put_object(Bucket=BUCKET, Key=key, Body=blob)
    return r["ETag"].strip('"')


def event(key, etag, bucket=BUCKET):
    """The shape S3 actually sends, including the URL-encoded key."""
    import urllib.parse
    return {"Records": [{
        "eventSource": "aws:s3", "eventName": "ObjectCreated:Put",
        "s3": {"bucket": {"name": bucket},
               "object": {"key": urllib.parse.quote_plus(key, safe="/"),
                          "eTag": f'"{etag}"'}}}]}


def keys(client, prefix=""):
    r = client.list_objects_v2(Bucket=BUCKET, Prefix=prefix)
    return sorted(o["Key"] for o in r.get("Contents", []))


def body(client, key):
    return client.get_object(Bucket=BUCKET, Key=key)["Body"].read()


# ── the happy path ───────────────────────────────────────────────────────────

def test_a_sheet_dropped_in_the_inbox_comes_back_priced(mod, bucket):
    blob = sheet()
    etag = upload(bucket, "inbox/orders.csv", blob)
    out = mod.lambda_handler(event("inbox/orders.csv", etag), None)

    run = out["runs"][0]
    assert run["status"] == "done"
    assert run["counts"]["rows"] == 12
    assert run["counts"]["quoted"] == 10
    assert run["counts"]["rejected"] == 2

    priced = body(bucket, run["result_key"]).decode("utf-8-sig")
    assert len(priced.strip().splitlines()) == 13      # header + 12 rows
    head = priced.splitlines()[0]
    # the provenance, not just the number
    assert "price_observed_on" in head and "price_match" in head


def test_the_run_record_is_written_for_the_page_to_read(mod, bucket):
    etag = upload(bucket, "inbox/orders.csv", sheet())
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    run_keys = keys(bucket, "runs/")
    assert len(run_keys) == 1
    doc = json.loads(body(bucket, run_keys[0]))
    assert doc["status"] == "done"
    assert doc["sha256"]
    assert doc["counts"]["notes"], "the work list should be in the record"


def test_the_ledger_is_written_and_carries_both_lanes(mod, bucket):
    etag = upload(bucket, "inbox/orders.csv", sheet())
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    log = body(bucket, "state/event_log.jsonl").decode()
    types = {}
    for line in log.splitlines():
        t = json.loads(line)["event_type"]
        types[t] = types.get(t, 0) + 1
    # the orders, and the price observations the quotes were computed from
    assert types == {"order_placed": 12, "order_quoted": 10,
                     "order_rejected": 2, "price_observed": 11}


# ── at-least-once delivery, which is the whole reason this is safe ───────────

def test_the_same_s3_event_delivered_twice_appends_nothing(mod, bucket):
    """S3 event notification is AT LEAST ONCE. This is not a hypothetical
    case — a retry after a timeout delivers the same event again."""
    etag = upload(bucket, "inbox/orders.csv", sheet())
    ev = event("inbox/orders.csv", etag)

    mod.lambda_handler(ev, None)
    first = body(bucket, "state/event_log.jsonl")
    n_runs = len(keys(bucket, "runs/"))

    mod.lambda_handler(ev, None)
    assert body(bucket, "state/event_log.jsonl") == first
    # and the same run id, so it overwrote its own record instead of making a
    # second one that looks like a second upload
    assert len(keys(bucket, "runs/")) == n_runs


def test_re_uploading_the_same_file_later_also_appends_nothing(mod, bucket):
    blob = sheet()
    e1 = upload(bucket, "inbox/orders.csv", blob)
    mod.lambda_handler(event("inbox/orders.csv", e1), None)
    first = body(bucket, "state/event_log.jsonl")

    e2 = upload(bucket, "inbox/orders-again.csv", blob)
    out = mod.lambda_handler(event("inbox/orders-again.csv", e2), None)
    assert body(bucket, "state/event_log.jsonl") == first
    assert out["runs"][0]["counts"]["placed"] == 0


def test_a_corrected_price_in_a_re_uploaded_sheet_does_append(mod, bucket):
    blob = sheet()
    e1 = upload(bucket, "inbox/orders.csv", blob)
    mod.lambda_handler(event("inbox/orders.csv", e1), None)
    before = body(bucket, "state/event_log.jsonl").count(b"\n")

    # one order's quantity changed: a new fact, so it must land
    changed = blob.replace(b"LW5CTVS,Black,8,1,1080,2026-09-02 09:15",
                           b"LW5CTVS,Black,8,2,1080,2026-09-02 09:15")
    assert changed != blob, "the fixture line to change was not found"
    e2 = upload(bucket, "inbox/orders-v2.csv", changed)
    mod.lambda_handler(event("inbox/orders-v2.csv", e2), None)
    assert body(bucket, "state/event_log.jsonl").count(b"\n") > before


def test_each_run_leaves_a_recoverable_copy_of_the_ledger(mod, bucket):
    etag = upload(bucket, "inbox/orders.csv", sheet())
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    hist = keys(bucket, "state/history/")
    assert len(hist) == 1
    assert body(bucket, hist[0]) == body(bucket, "state/event_log.jsonl")


def test_a_run_that_would_shrink_the_ledger_fails_and_publishes_nothing(
        mod, bucket, monkeypatch):
    etag = upload(bucket, "inbox/orders.csv", sheet())
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    kept = body(bucket, "state/event_log.jsonl")

    # The stored log is intact but the read comes back empty — a wrong prefix,
    # a bucket rebound elsewhere. A small sheet would then be priced from
    # nothing and its short log written over the real one.
    real = mod.get_bytes
    monkeypatch.setattr(mod, "get_bytes",
                        lambda c, b, k: b"" if k == mod.LEDGER_KEY
                        else real(c, b, k))
    small = ("客户,商品名称,款号,数量,下单时间\n"
             "Solo,Align High-Rise Pant 25\",LW5CTVS,1,2026-09-02\n").encode()
    e2 = upload(bucket, "inbox/small.csv", small)
    with pytest.raises(RuntimeError, match="refusing to shrink"):
        mod.lambda_handler(event("inbox/small.csv", e2), None)
    assert body(bucket, "state/event_log.jsonl") == kept
    assert not [k for k in keys(bucket, "results/") if "small" in k]


# ── refusals: quarantined, never retried ─────────────────────────────────────

def test_a_file_whose_columns_cannot_be_read_is_quarantined_not_retried(
        mod, bucket):
    """Raising would make Lambda retry twice and then dead-letter it. A CSV
    with the wrong columns will be just as wrong the third time, and a retry
    loop on a poison object is how a free tier stops being free."""
    etag = upload(bucket, "inbox/wrong.csv", b"a,b,c\n1,2,3\n")
    out = mod.lambda_handler(event("inbox/wrong.csv", etag), None)
    assert out["runs"][0]["status"] == "refused"
    q = keys(bucket, "quarantine/")
    assert len(q) == 1
    doc = json.loads(body(bucket, q[0]))
    assert "columns could not be read" in doc["reason"]
    assert keys(bucket, "results/") == []


def test_an_empty_object_is_refused(mod, bucket):
    etag = upload(bucket, "inbox/empty.csv", b"")
    out = mod.lambda_handler(event("inbox/empty.csv", etag), None)
    assert out["runs"][0]["status"] == "refused"


def test_an_oversized_object_is_refused_before_it_is_downloaded(
        mod, bucket, monkeypatch):
    monkeypatch.setattr(mod, "MAX_INPUT", 100)
    etag = upload(bucket, "inbox/big.csv", sheet())
    out = mod.lambda_handler(event("inbox/big.csv", etag), None)
    assert out["runs"][0]["status"] == "refused"
    assert "larger than" in out["runs"][0]["reason"]


def test_a_real_fault_raises_so_lambda_retries_and_cloudwatch_sees_it(
        mod, bucket, monkeypatch):
    monkeypatch.setattr(mod, "PLATFORM", Path("/nonexistent"))
    etag = upload(bucket, "inbox/orders.csv", sheet())
    with pytest.raises(RuntimeError, match="platform is not at"):
        mod.lambda_handler(event("inbox/orders.csv", etag), None)
    # but the failure was recorded first, so the page can show it
    doc = json.loads(body(bucket, keys(bucket, "runs/")[0]))
    assert doc["status"] == "failed"


# ── what it ignores ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", [
    "results/priced.csv",              # its own output — no loops
    "state/event_log.jsonl",
    "state/history/2026-09-17-x.jsonl",
    "runs/2026-09-17-x.json",
    "quarantine/2026-09-17-x.json",
])
def test_objects_outside_the_inbox_are_ignored_entirely(mod, bucket, key):
    """The loop this prevents is the expensive one: the handler writes to
    results/, runs/ and state/ in the same bucket the trigger watches."""
    etag = upload(bucket, key, b"x,y\n1,2\n")
    out = mod.lambda_handler(event(key, etag), None)
    assert out["runs"] == []
    assert keys(bucket, "quarantine/") == [] or key.startswith("quarantine/")


@pytest.mark.parametrize("name", ["orders.xlsx", "orders.pdf", "photo.png",
                                  "订单.numbers"])
def test_a_non_csv_in_the_inbox_is_refused_with_advice_not_silence(
        mod, bucket, name):
    """The S3 notification has no suffix filter on purpose. Filtering to .csv
    would make dropping an .xlsx produce NOTHING — no run, no error, no note —
    and she would wait for a download that was never coming."""
    etag = upload(bucket, f"inbox/{name}", b"not a csv")
    out = mod.lambda_handler(event(f"inbox/{name}", etag), None)
    assert out["runs"][0]["status"] == "refused"
    doc = json.loads(body(bucket, keys(bucket, "quarantine/")[0]))
    assert "is not a CSV" in doc["reason"]
    assert "Save As" in doc["reason"]     # it says what to do
    assert keys(bucket, "results/") == []


def test_a_folder_marker_object_is_ignored(mod, bucket):
    # The S3 console creates a zero-byte "inbox/" object when you make a
    # folder. It is an ObjectCreated event and it is not a spreadsheet.
    etag = upload(bucket, "inbox/", b"")
    out = mod.lambda_handler(event("inbox/", etag), None)
    assert out["runs"] == []


def test_its_own_results_cannot_retrigger_it(mod, bucket):
    """The loop that costs money. results/ is outside inbox/, and the
    Terraform's notification filter is scoped to inbox/ as well — belt and
    braces, because one of the two is a line in a file somebody could edit."""
    etag = upload(bucket, "inbox/orders.csv", sheet())
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    out = keys(bucket, "results/")[0]
    again = mod.lambda_handler(event(out, "abc123"), None)
    assert again["runs"] == []


# ── the details that break in production and nowhere else ────────────────────

def test_a_chinese_filename_arrives_percent_encoded_and_is_still_found(
        mod, bucket):
    """S3 event keys are URL-encoded, with + for spaces. Reading the key
    unescaped is a NoSuchKey on a file that is plainly there."""
    key = "inbox/订单 9月.csv"
    etag = upload(bucket, key, sheet())
    out = mod.lambda_handler(event(key, etag), None)
    assert out["runs"][0]["status"] == "done"
    assert out["runs"][0]["input_key"] == key


def test_the_run_id_is_stable_for_one_object_version(mod):
    a = mod.run_id_for("inbox/orders.csv", "d41d8cd98f00b204e9800998ecf8427e")
    b = mod.run_id_for("inbox/orders.csv", "d41d8cd98f00b204e9800998ecf8427e")
    c = mod.run_id_for("inbox/orders.csv", "0badc0de00000000000000000000beef")
    assert a == b and a != c
    assert "/" not in a.replace("-", "") and " " not in a


def test_the_run_id_is_safe_even_from_a_hostile_filename(mod):
    rid = mod.run_id_for("inbox/../../etc/passwd.csv", "abc")
    assert "/" not in rid and ".." not in rid


def test_nothing_is_ever_deleted(mod, bucket):
    """The execution role has no DeleteObject permission, so this would fail
    at runtime anyway — but the code should not try."""
    # Parsed, not grepped. A substring scan matched the docstring that
    # EXPLAINS why deletion is absent, which is the wrong thing to fail on:
    # the claim is about the code, so the check has to read the code.
    import ast
    tree = ast.parse((HERE.parent / "handler" / "price_orders.py").read_text())
    called = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    called |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not called & {"delete_object", "delete_objects", "delete_bucket"}, \
        "the handler calls a delete"

    etag = upload(bucket, "inbox/orders.csv", sheet())
    before = set(keys(bucket))
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    assert before <= set(keys(bucket)), "an object disappeared"


def test_the_input_is_kept_so_the_ledger_can_be_re_derived(mod, bucket):
    etag = upload(bucket, "inbox/orders.csv", sheet())
    mod.lambda_handler(event("inbox/orders.csv", etag), None)
    assert body(bucket, "inbox/orders.csv") == sheet()


# ── conservation ─────────────────────────────────────────────────────────────

def test_conservation_catches_a_broken_count_and_not_a_correct_replay(mod):
    c = mod.conservation
    assert c({"rows": 12, "accepted": 12, "refused": 0}) == []
    assert c({"rows": 12, "accepted": 11, "refused": 0}) == [
        "12 rows != 11 accepted + 0 refused"]
    # a replay reports zeros, which is correct
    assert c({"accepted": 12, "quoted": 0, "rejected": 0}) == []
    assert c({"accepted": 12, "quoted": 13, "rejected": 1}) != []
    # both appending lanes counted
    assert c({"placed": 12, "quoted": 10, "rejected": 2, "prices_new": 11,
              "events_new": 35}) == []
    assert c({"placed": 12, "quoted": 10, "rejected": 2, "prices_new": 11,
              "events_new": 24}) != []
    assert c({}) == []


def test_the_counts_parser_returns_gaps_not_zeros(mod):
    assert mod.parse_counts("nothing here\n") == {}


# ── the expensive one, run last ──────────────────────────────────────────────

@pytest.mark.skipif(not DECISIONS.exists(),
                    reason="run dispatch.run --emit-decisions /tmp/decisions.jsonl")
def test_the_whole_chain_including_the_planner_and_the_marts(
        mod, bucket, monkeypatch):
    """Everything the two GitHub workflows did, in one Lambda invocation:
    price the sheet, ingest the planner's decisions, build the marts.

    The ordering still matters and is still declared — decisions after the
    intake because both append to one log, ledger before results because a
    result without its log is an unreconstructible quote. It is now step order
    in one function instead of `needs:` between two jobs, which is what
    happens when the work stops crossing a cloud boundary."""
    monkeypatch.setattr(mod, "RUN_DBT", True)
    monkeypatch.setattr(mod, "DECISIONS", DECISIONS)
    etag = upload(bucket, "inbox/orders.csv", sheet())
    out = mod.lambda_handler(event("inbox/orders.csv", etag), None)

    run = out["runs"][0]
    counts = run["counts"]
    assert run["status"] == "done"
    assert counts["decisions"] == 80
    assert counts["dbt_error"] == 0 and counts["dbt_pass"] > 0
    assert counts["rows"] == 12
    assert body(bucket, run["result_key"])
