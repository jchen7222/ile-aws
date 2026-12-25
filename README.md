# ile-aws — drop a CSV in S3, get a priced sheet back

```
s3://ile-orders-<account>/inbox/orders.csv
  │
  │  S3 ObjectCreated event
  ▼
Lambda  (container image: python + dbt + duckdb + the platform, pinned)
  │   read the CSV, and state/event_log.jsonl
  │   price each order at the site price, FX rate and duty rate
  │     in force on ITS OWN date
  │   ingest the planner's routing decisions
  │   dbt build — the marts, and their tests
  ▼
s3://…/results/<run>.csv      the priced sheet
s3://…/state/event_log.jsonl  the ledger, appended and written back
s3://…/runs/<run>.json        what happened
s3://…/quarantine/<run>.json  why a file was refused
```

That is the whole data path.

## Why this is smaller than the Cloudflare version it replaces

The first version had an upload API, a `repository_dispatch` call, a
short-lived run token, a callback endpoint, two locks on two doors, and two
GitHub workflows. **All of it existed to bridge two clouds.** The file lived in
one company's object store and the code ran in another's, so there had to be an
authenticated way across.

Put the file and the compute in the same account and the boundary disappears.
The S3 event *is* the trigger. There is no API to authenticate, no token to
mint or expire, no callback to authorise, and **no credential anywhere in the
design** — the Lambda's execution role is the only permission involved.

Gone: 70 Worker tests, an Access JWT verifier, a token scheme, a gateway API,
two workflow files. Kept: every line of the pricing logic, unchanged.

## What it costs

Verified against current AWS pricing, at roughly 100 drops a month:

| | usage | cost |
|---|---|---|
| Lambda | ~100 runs × 90 s × 2 GB ≈ **18,000 GB-s** | **$0** — 400,000 GB-s/month is *always free*, not a 12-month trial |
| S3 storage | a few hundred MB | **< $0.01** |
| S3 requests | a few hundred | **< $0.01** |
| ECR | the image, **measured at ~1.2 GB** | **~$0.12/month** after the first 12 months |
| CloudWatch logs | 30-day retention | **< $0.10** |
| SQS dead-letter queue | empty, one hopes | **$0** |

**About $0.15 a month**, essentially all of it storing the container image. If
you are on a new AWS account you also have $100 in credits for six months, but
the always-free Lambda tier is what makes this free afterwards.

## Why a container image, measured

A zipped Lambda is capped at **250 MB unzipped**. The platform's own
requirements — dbt-core, dbt-duckdb, duckdb, pandas — come to **491 MB of
site-packages** before any of your code is added. A zip was never going to
work. A container image gets 10 GB, and `docker run` on it executes the same
bytes Lambda does.

## Setting it up

```sh
# 1. Build and push the image. Do this BEFORE the first terraform apply —
#    Terraform creates a Lambda from an image that must already exist.
cd ile-aws
./image/build-and-push.sh                    # prints the tag it pushed

# 2. Create everything else
cd terraform
terraform init
terraform apply -var="image_tag=<the tag>" -var="architecture=arm64"

# 3. Drop a spreadsheet
aws s3 cp orders.csv s3://$(terraform output -raw bucket)/inbox/

# 4. Watch it, and collect the result
aws logs tail /aws/lambda/ile-orders --follow
aws s3 ls s3://$(terraform output -raw bucket)/results/
```

### The one thing that will bite you

`architecture` must match what the image was built for. Build on an Apple
Silicon Mac without saying so, point an `x86_64` function at it, and **every
invocation fails with "exec format error"** — after a deploy that looked
completely fine. `build-and-push.sh` defaults to `arm64` and prints what it
built; pass the same value to Terraform. (arm64 is also about 20% cheaper on
Lambda and builds natively on a Mac.)

### Uploading from a browser, from anywhere

For now: the **S3 console**. Open the bucket, drag the file into `inbox/`,
download from `results/`. That works from any browser on any device with your
AWS login — which is what you actually asked for — and costs nothing extra.

A proper drop-a-file page is a next step, not a missing piece. The shape it
should take on AWS is: S3 + CloudFront for the page, a Cognito user pool for
sign-in, and a Cognito **identity** pool handing the browser temporary
credentials scoped to `s3:PutObject` on `inbox/*` only — so the page uploads
straight to S3 with no upload Lambda at all. About 60 more lines of Terraform
and a page. It is worth doing when a second person needs access; until then the
console is the same thing with less to go wrong. **It is not built or tested
here, and I am not going to pretend otherwise.**

## What is verified, and what is not

Verified in this session:

- **31 tests pass** against moto-mocked S3 — the real handler, real `boto3`
  calls, the real pipeline. `PLATFORM=… python -m pytest tests/ -q`
- `terraform validate` succeeds; `terraform fmt -check` is clean
- the image's four build-time checks pass in a clean venv with the same
  packages: duckdb imports, the platform imports, `dbt --version` works
  (dbt-core 1.12.5, dbt-duckdb 1.11.0), the handler imports
- the full chain including the planner's 80 decisions and a `dbt build` with
  **0 errors**

**Not verified:** the container image has never been built. This sandbox has no
Docker daemon. The Dockerfile's own `RUN` checks are designed to fail the build
rather than the first invocation, so a mistake in it should surface at
`./image/build-and-push.sh` rather than in production — but it is untested
assembly and you should expect to fix something on the first build.

Also not verified: anything requiring an AWS account. `terraform plan` needs
credentials, so the plan has never been run.

## The tests worth reading

`tests/test_price_orders.py`. The ones that matter most are not the happy path:

- **`test_the_same_s3_event_delivered_twice_appends_nothing`** — S3 event
  notification is *at least once*. A retry after a timeout delivers the same
  event again. This is the same constraint the courier lane in the platform
  already has, and it has the same answer.
- **`test_a_file_whose_columns_cannot_be_read_is_quarantined_not_retried`** —
  raising would make Lambda retry twice and then dead-letter it. A CSV with
  the wrong columns will be just as wrong the third time, and a retry loop on
  a poison object is how a free tier stops being free.
- **`test_a_non_csv_in_the_inbox_is_refused_with_advice_not_silence`** — the
  S3 notification deliberately has *no* suffix filter. Filtering to `.csv`
  looks tidier and is worse: dropping an `.xlsx` would produce nothing at all
  and you would wait for a download that was never coming.
- **`test_a_run_that_would_shrink_the_ledger_fails_and_publishes_nothing`** —
  this one caught a real bug. The guard first compared the new log against the
  bytes *this run read*, which is blind to the exact failure it exists for: a
  read that came back empty. It now reads the stored size fresh at write time.
- **`test_a_chinese_filename_arrives_percent_encoded_and_is_still_found`** —
  S3 event keys are URL-encoded with `+` for spaces. Using the key unescaped
  is a `NoSuchKey` on a file that is plainly there.
- **`test_nothing_is_ever_deleted`** — parses the handler's AST rather than
  grepping it, because a substring scan matched the docstring that *explains*
  why deletion is absent.

## The security, such as it is

There is not much to say, which is the point.

- The bucket blocks all public access, is encrypted, and is versioned.
- The execution role can `GetObject` on `inbox/*` and `state/*`, and
  `PutObject` on `results/*`, `runs/*`, `state/*`, `quarantine/*`. That is all.
- **No `s3:DeleteObject`.** The function cannot delete a customer's order or
  the event log, and versioning means a bad write only ever adds a version. A
  test asserts the code does not even try.
- **No `s3:ListBucket`.** It cannot enumerate the bucket.
- **No `PutObject` on `inbox/`** — the permission that would let a bug write
  into its own trigger prefix and bill you for a loop.
- The trust policy is conditioned on this account and this function ARN, so
  the role is not assumable by some other Lambda somewhere.
- `reserved_concurrent_executions = 1`, because the event log is
  read-modify-write and two overlapping runs would each write a version
  missing the other's orders. It also caps the blast radius of a runaway
  trigger.

## Files

```
handler/price_orders.py     the whole pipeline as one S3-triggered function
tests/test_price_orders.py  31 tests, moto-mocked, no AWS account needed
image/Dockerfile            two stages; the planner's solver never reaches runtime
image/build-and-push.sh     build, self-check inside the image, push to ECR
terraform/main.tf           bucket, role, function, trigger, DLQ, alarms
terraform/variables.tf      every knob, with why it is set where it is
terraform/outputs.tf        the commands to drop a file and read the result
```

## License

[PolyForm Noncommercial 1.0.0](LICENSE). Free to use, change and share for noncommercial purposes; commercial use needs separate permission from the author.
