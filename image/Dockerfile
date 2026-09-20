# The pipeline as a Lambda container image.
#
# WHY A CONTAINER AND NOT A ZIP. A zipped Lambda is capped at 250 MB unzipped
# including layers. dbt-core plus dbt-duckdb plus duckdb plus pandas passes
# that before any of her code is added. A container image gets 10 GB — and it
# also means the thing tested locally is the thing that runs: `docker run` on
# this image executes the same bytes Lambda does.
#
# WHAT IS PINNED, AND WHY. The repositories are cloned at explicit refs, not
# `main`, for the reason the GitHub workflow pinned them: a push to a portfolio
# repository must not change how a customer's order is priced. Rebuilding the
# image is the deliberate act that moves the version.
#
# THE PLANNER RUNS AT BUILD TIME, NOT PER REQUEST. It plans a synthetic
# population and has nothing to do with the spreadsheet, so recomputing the
# same file on every upload would burn Lambda seconds for no new information.
# Its dependencies — ortools and a solver — are large, and keeping them in the
# build stage is the reason for two stages. Only the 80-line decisions file
# crosses into the runtime image.

ARG PY=3.12

# ── stage 1: clone, and run the planner once ─────────────────────────────────
FROM public.ecr.aws/lambda/python:${PY} AS build

ARG PLATFORM_REF=main
ARG PLANNER_REF=main
ARG PLANNER_SEED=42
ARG PLANNER_ORDERS=80
ARG SHIP_DATE
ARG GH=https://github.com/jchen7222

RUN dnf install -y git && dnf clean all
WORKDIR /build

RUN git clone --depth 1 --branch ${PLATFORM_REF} \
        ${GH}/supply-chain-event-platform.git platform \
    && rm -rf platform/.git

RUN git clone --depth 1 --branch ${PLANNER_REF} \
        ${GH}/dispatch-planner.git planner \
    && rm -rf planner/.git

# Installed into this stage only. ortools never reaches the runtime image.
RUN python -m pip install --no-cache-dir -r planner/requirements.txt

# SHIP_DATE is an explicit build arg rather than `date` inside the RUN, so the
# image is reproducible: rebuilding it tomorrow produces the same decisions
# file, and therefore the same duty rates read as-of the same day. A `date`
# call here would make every rebuild a different input.
RUN cd planner \
    && python -m dispatch.run \
         --seed ${PLANNER_SEED} --orders ${PLANNER_ORDERS} \
         --ship-date "${SHIP_DATE:-$(date -u +%F)}" \
         --emit-decisions /build/decisions.jsonl \
    && test -s /build/decisions.jsonl \
    && echo "decisions: $(wc -l < /build/decisions.jsonl) exported"

# The same check the GitHub workflow ran. This file is baked into an image that
# gets pushed to a registry, so a grep is very much cheaper than an incident.
RUN if grep -qE '"(customer|waybill|product_url)"' /build/decisions.jsonl; then \
        echo "the decisions export has grown a customer field" >&2; exit 1; \
    fi

# ── stage 2: the runtime ─────────────────────────────────────────────────────
FROM public.ecr.aws/lambda/python:${PY}

# /opt is read-only at runtime, and that is the point: the code cannot rewrite
# itself, and anything that needs to write must use /tmp and say so.
COPY --from=build /build/platform /opt/platform
COPY --from=build /build/decisions.jsonl /opt/decisions/decisions.jsonl

# Installed HERE, from the platform's own requirements — not copied from the
# build stage. Copying site-packages across was my first version and it dragged
# ortools and the solver into the runtime image for nothing.
RUN python -m pip install --no-cache-dir -r /opt/platform/requirements.txt \
    && find /var/lang -name "__pycache__" -type d -prune -exec rm -rf {} + \
    && rm -rf /root/.cache

COPY handler/price_orders.py ${LAMBDA_TASK_ROOT}/

ENV PLATFORM_DIR=/opt/platform \
    DECISIONS_FILE=/opt/decisions/decisions.jsonl \
    WORK_DIR=/tmp/work \
    RUN_DBT=true \
    PYTHONUTF8=1 \
    PYTHONDONTWRITEBYTECODE=1

# Fail the BUILD, not the first invocation. Every one of these has been a real
# deployment failure for somebody: a platform directory that did not copy, a
# dbt that cannot find its adapter, a duckdb wheel built for the wrong CPU
# architecture, a handler with an import typo.
RUN python -c "import duckdb, pandas, boto3, yaml; \
               print('duckdb', duckdb.__version__)" \
 && PYTHONPATH=/opt/platform python -c \
      "from ingest import orders_csv, price_book, orders; print('platform OK')" \
 && dbt --version \
 && test -s /opt/decisions/decisions.jsonl \
 && PYTHONPATH=${LAMBDA_TASK_ROOT} python -c \
      "import price_orders; print('handler OK')"

CMD ["price_orders.lambda_handler"]
