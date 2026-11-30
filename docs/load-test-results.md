# P2-K — load test results

What this file is: the measurement P2-K asks for — 605 concurrent users, 100 uploading, 500
reading, 5 asking the agent for a channel decision — run against this repository's own stack, with
the numbers, the gate, and the deviations from the wording of the requirement. Everything below was
produced by the two commands in [Reproducing it](#reproducing-it) on the reference machine, and the
raw Locust CSVs are gitignored (`loadtest/results/`) because they are large, machine-specific and
regenerable; the figures that matter are transcribed here and checked by a script.

**The headline, stated first because a table can hide it: the latency targets are not met at 605
concurrent users.** Measured p95 on the six-worker configuration is 1.5–12 seconds per route
against targets of 0.5–3 seconds, and 4.7% of requests failed. The cause is identified, the
cheapest half of the fix is in the tree, and what remains is a deployment change this slice does
not make. Details in [Why it fails](#why-it-fails-the-connection-pool-not-the-query).

## The profile

| Population | Count | Routes | Think time |
|---|---|---|---|
| `UploadUser` | 100 | `POST /api/v1/contracts` | 1–3 s |
| `ReadUser` | 500 | contracts list (5), dashboard (2), contract detail (2), contract fields (2), agent decisions (1) | 1–3 s |
| `AgentUser` | 5 | `POST /api/v1/agent/decisions` | 2–4 s |

Six decisions shape what those numbers mean, and all six are documented at the top of
`loadtest/locustfile.py` rather than here:

- **One login, not 605.** The harness authenticates once in `test_start` and shares the token, and
  re-authenticates exactly once if it expires. `POST /auth/login` verifies an Argon2id hash, so 605
  simultaneous logins would measure the KDF, not the routes. **These numbers say nothing about login
  throughput.**
- **`fixed_count`, not `weight`.** Weights give a ratio that only approximates 100/500/5 once `-u`
  is chosen; a run with the wrong `-u` would silently measure a different profile while still
  looking right.
- **Think time is part of the profile.** "Concurrent users" here means 605 resident greenlets each
  dwelling between requests. Zero dwell would measure saturation, a harsher experiment than the
  acceptance criteria describe.
- **Every upload is a distinct row.** `customer_ref` carries a `loadtest-<hex>` suffix, because
  ingestion is idempotent per tenant on SHA-256 and a repeated body is answered `409` by design.
- **Reads are five routes, each gated separately.** A pooled read p95 would hide the dashboard's
  ~10 `COUNT`s behind the cheap list route, so `check_results.py` requires every read route to meet
  the bound on its own.
- **The agent population seeds its own contract.** A decision is refused (`409`) for a contract with
  no consent, a blocking field, or no approved contact value, so `_seed_contract` uploads a fixture
  document with a *labelled* e-mail address (`extractors.py` scores it 0.95, above the review
  threshold, where an unlabelled one at 0.85 would land in `pending_review` and block the pipeline),
  waits for extraction, then grants consent — re-reading the row and retrying on `409` because
  `Contract.version` is a `version_id_col` and the extraction worker bumps it in the transaction
  that writes the field rows.

## Deviations from the requirement's wording

| The requirement says | What this does | Why |
|---|---|---|
| scale `extraction-worker` to 4 replicas | scale the **`extractor`** service to 4 | there is no `extraction-worker` service; the worker's Compose service is named `extractor` (`docker-compose.yml`, `Dockerfile.backend`) |
| `docker compose up --scale extractor=4` | requires the `loadtest/compose.scale.yml` overlay | Compose refuses to scale a service that publishes a fixed host port, and the extractor publishes `127.0.0.1:9107` for Prometheus. The overlay drops that port for this run only; the shipped stack is untouched |
| "5 agent calls per replica" | **5 fixed agent users** in one population | the property under test is the agent route's latency under concurrency, and 5 users is what P2-K's own profile figure (100/500/5) means. 5-per-replica would have been 20 greenlets against 4 replicas, a number the requirement never states |
| the API serves 605 users | the API gets **6 uvicorn workers, not replicas** | the API publishes a fixed port too, so `--scale api=2` fails for the same reason. The ceilings that bind (connection pool, anyio threadpool) are per *process*, so a worker is equivalent to a replica for this question and needs no proxy |
| extractor scan interval | `EXTRACTION_SCAN_POLL_INTERVAL_SECONDS=5` under the overlay | the shipped 900 s is an *idle* interval; a freshly booted replica that finds nothing sleeps fifteen minutes, so a scaled-pool smoke would measure patience rather than whether four replicas share one queue |
| Kafka | nothing to kill: `event_transport=none` | there is **no Kafka** in `backend/app` — the durable path is the transactional outbox (`outbox` table, `FOR UPDATE SKIP LOCKED` leases). The P2-L "kill the broker" drill has to target the outbox relay instead |

The `-r 605` spawn rate also makes Locust print its own "rates above 100 cause issues" warning. It
spawned the full 605 without error, so the figure stands, but the ramp is unrealistic: real traffic
does not arrive all at once.

## Result: the gate fails

```
$ python loadtest/check_results.py loadtest/results/p2k_stats.csv
route                        count  fail    p95 ms   target
upload: ingest contract       2304    98     12000     3000  SLOW
read: contracts list          6663   379      8300      500  SLOW
read: contract detail         2464   103      4400      500  SLOW
read: contract fields         2538    69      1500      500  SLOW
read: dashboard               2537   111      8000      500  SLOW
read: agent decisions         1284    71      8300      500  SLOW
agent: decide channel           60     8     27000    15000  SLOW
```

Total: 17,850 requests in 120 s, 149.8 requests/second, **839 failed (4.7%)**, aggregate p95 8.3 s.
Exit code `1` — `check_results.py` returns `0` only if every route meets its target *and* nothing
failed, so this run is a recorded failure rather than a passing figure with a caveat underneath it.

Two details are worth reading out of that table. The **medians are inside the targets** — 290–440 ms
for the reads, 1.2 s for uploads — so the queries are not slow; the tail is. And the tail is not
uniform: `read: contract fields` (p95 1.5 s) is an order of magnitude cheaper than
`read: contracts list` (p95 8.3 s), which is what a shared queue looks like when one route's
service time is longer than another's.

### Two runs, one variable

| | 4 workers (80 connections) | 6 workers (120 connections) |
|---|---|---|
| Requests | 10,295 | 17,850 |
| Throughput | 89.5 req/s | **149.8 req/s** |
| Failures | 1,292 (12.5%) | **839 (4.7%)** |
| Aggregate p95 | 30,000 ms | **8,300 ms** |
| Upload p95 | 33,000 ms | 12,000 ms |
| Contracts-list p95 | 29,000 ms | 8,300 ms |
| Agent-decide p95 | 38,000 ms | 27,000 ms |

The 4-worker CSV is kept beside the final one (`loadtest/results/p2k_4workers_stats.csv`) so the
comparison is checkable rather than asserted. Going from four workers to six bought **+67%
throughput and a 2.7× drop in p95**, and every failure in both runs is the same message:
`QueuePool limit of size N overflow M reached, connection timed out, timeout 5.00`.

### The run before either of those

The first attempt ran the shipped `Dockerfile.backend` command — one `uvicorn`, no `--workers` —
against 605 users and produced **122 requests with 120 failures and a 63-second median, ~1.3
requests/second**. Its CSV has since been overwritten by the two runs above, so the figure is from
the run and the API's own log rather than re-readable from the tree; the log line is
`QueuePool limit of size 20 overflow 10 reached`, and at the time `pool_timeout` had never been set,
so SQLAlchemy's 30-second default applied. That is the measurement this slice's code change comes
from.

## Why it fails: the connection pool, not the query

Four facts, each measured rather than inferred:

1. **One uvicorn process is one set of ceilings.** `Dockerfile.backend` runs `uvicorn app.main:app`
   with no `--workers`, so there is one CPython process: one connection pool (`DB_POOL_SIZE` 20 +
   `DB_MAX_OVERFLOW` 10 by default) and one anyio threadpool of 40. Every business route is a sync
   `def` — only the two `/health` probes are async — so each in-flight request holds **one thread and
   one connection for its whole service time**.
2. **A saturated pool used to become a stalled thread.** With `pool_timeout` unset, a request that
   lost the race for a connection waited 30 seconds before being refused. Queue ÷ stall ≈ 1.3
   requests/second — which is precisely the figure the first run reported, and why the latency
   showed up as 63 seconds rather than as a fast rejection.
3. **The arithmetic of the offered rate.** 605 users with 1–3 s of think time offer roughly 250–300
   requests/second. Connections needed to avoid queueing is rate × service time; at a measured
   service time around 0.4 s that is ~100–120. Eighty connections (4 workers) is below it, which is
   why four workers failed; 120 (6 workers) sits at its edge, which is why six workers still failed
   4.7%.
4. **Neither MySQL nor the host is the constraint.** `Max_used_connections` peaked at **91 of 151**,
   and the host has 12 CPUs and reported no saturation. The pool is the only thing that filled.

## What changed in the tree

| Change | Where | Why |
|---|---|---|
| `db_pool_timeout_seconds: float = 5.0` (`gt=0, le=300`) | `backend/app/core/config.py` | a timeout is a *failure-mode* selector: five seconds refuses a request while the client is still waiting, thirty seconds buries it |
| `kwargs["pool_timeout"] = settings.db_pool_timeout_seconds` | `backend/app/db/session.py` | passed explicitly so SQLAlchemy's 30-second default cannot come back silently |
| `EXPECTED_NUMERIC_SETTINGS` 50 → 51 | `backend/tests/test_limit_guards.py` | the anti-vacuity pin on bounded numeric settings, kept honest |
| `api` runs `--workers 6`, `DB_POOL_SIZE=15`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT_SECONDS=5` | `loadtest/compose.scale.yml` | the only lever that works without a proxy; see the deviation table |
| Extractor fixed port dropped, scan interval 5 s | `loadtest/compose.scale.yml` | makes `--scale extractor=4` legal and the claim predicate observable |

The connection budget in the overlay is written down because MySQL allows 151 and the stack has to
stay under it:

```
api            6 workers x (15 pool + 5 overflow) = 120
extractor      4 replicas x ~1 held                =   4
relay, scheduler, planner, expiry, scanner,
attention, pruner, migrate  x ~1 each              =   8
                                                      ---
                                                      132  <= 151
```

Six workers rather than eight is deliberate arithmetic, not caution: 8 × 20 = 160 would exceed
MySQL's cap, so eight workers would need a *smaller* per-process pool (12+4), and the supply would
stay at 128 — the same place, with an extra variable. Going meaningfully past 150 requests/second
needs more connections than one MySQL will hand out.

## The scale bullet: four extractor replicas share one queue

```
$ docker compose -f docker-compose.yml -f loadtest/compose.scale.yml up -d --scale extractor=4
$ python loadtest/scale_smoke.py
PASS ingested 4 documents: [13, 14, 15, 16]
PASS extracted 4 documents from the scaled pool: {13: 4, 14: 4, 15: 4, 16: 5}
  contract-agent-extractor-1: +3 extracted
  contract-agent-extractor-2: +0 extracted
  contract-agent-extractor-3: +1 extracted
  contract-agent-extractor-4: +0 extracted
PASS 4 documents claimed once each across 2/4 replicas
```

The claim this supports is the one P2-K asks for: four replicas pull from a single queue with no
duplicate work and no lost work. The assertion is on the *delta* of each replica's
`contracts_extracted_total` (a per-process counter, so summing over replicas only means something
as a difference), and the total delta equals the number of documents ingested. That two of the four
replicas did the work is not a defect — the lease is `FOR UPDATE SKIP LOCKED`, so whoever asks first
wins, and a pool of four idle replicas is exactly what protects against one replica's death.

## What would be needed to meet the targets

The stack serves ~150 requests/second at 4.7% failures; the profile offers ~250–300. Closing that
gap is not a code change and not a tuning knob inside one container:

- **more connection supply than MySQL will give one database** — either raise
  `max_connections` (and the container's memory), or put a pooler (ProxySQL, PgBouncer-equivalent)
  in front so multiple API processes multiplex onto fewer server connections;
- **or more hosts** — several API containers behind a proxy, each with its own 20-connection pool,
  which means adding the proxy this slice deliberately avoided;
- **or a cheaper service time** — the read routes are `COUNT`-heavy (the dashboard alone issues
  ~10), so caching or pre-aggregation would move the arithmetic, at the cost of a staleness
  question the dashboard does not currently have.

Any of those is a deployment-architecture decision with its own round of measurement, which is why
this file records the ceiling rather than a convenient number.

## What this does not prove

- **Login throughput** — one token is shared for the whole run, by design.
- **Extraction throughput** — the extraction path is exercised by the four-replica smoke above, not
  by the 605-user profile, which never uploads a document to the extraction queue.
- **Behaviour past 120 s** — pool recycling (`DB_POOL_RECYCLE_SECONDS`, 1800 s), token refresh under
  sustained load and any slow memory growth are all outside a two-minute run.
- **Anything about a different machine** — these are one host's numbers: 12 CPUs, MySQL with
  `max_connections=151`, Docker 29.8.1 / Compose v5.5.1, `locust==2.32.5`.
- **A passing gate.** The targets are not met at 605 users on this stack, and `check_results.py`
  exits non-zero. That is the finding.

## Reproducing it

```bash
# 1. the stack, with the overlay that makes four extractor replicas legal
docker compose -f docker-compose.yml -f loadtest/compose.scale.yml up -d --scale extractor=4

# 2. a real account on that stack (no credential is committed; see `_credentials`)
LOAD_TENANT=acme LOAD_EMAIL=... LOAD_PASSWORD=... \
  python -m locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \
         --headless -u 605 -r 605 -t 120s --csv loadtest/results/p2k

# 3. the gate: exit 0 only if every route met its target and nothing failed
python loadtest/check_results.py loadtest/results/p2k_stats.csv

# 4. the four-replica claim, without Locust
python loadtest/scale_smoke.py
```

`LOAD_UPLOAD_USERS` / `LOAD_READ_USERS` / `LOAD_AGENT_USERS` override the 100/500/5 counts so a
smoke-sized run can be taken first — and are read **at import**, so exporting them in one shell and
running the full profile in the next silently measures the smoke profile instead. That happened
here once, and the run it produced (2,143 requests, 0 failures, upload p95 1.3 s) was nearly
reported as a passing 605 until the request counts were checked against `-u`.

## Cleanup

The profile's rows are identifiable by their prefix, and every child table (`extracted_fields`,
`agent_decisions`, `notifications`, `customer_responses`, `escalations`) declares
`ondelete="CASCADE"` on its contract foreign key, so two statements suffice:

```sql
DELETE FROM outbox WHERE payload LIKE '%loadtest-%';
DELETE FROM contracts WHERE customer_ref LIKE 'loadtest-%';
```

On a disposable stack, `docker compose down -v` is cheaper and leaves nothing behind.
