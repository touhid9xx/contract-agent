# P2-K — load test results

What this file is: the measurement P2-K asks for — 605 concurrent users, 100 uploading, 500
reading, 5 asking the agent for a channel decision — run against this repository's own stack, with
the numbers, the gate, and the deviations from the wording of the requirement. Everything below was
produced by the commands in [Reproducing it](#reproducing-it) on the reference machine, and the raw
Locust CSVs are gitignored (`loadtest/results/`) because they are large, machine-specific and
regenerable; the figures that matter are transcribed here and checked by
`loadtest/check_results.py`.

**The headline, stated first because a table can hide it: the latency targets are not met at 605
concurrent users.** Measured p95 is 11–25 seconds per route against targets of 0.5–3 seconds, and
6–10% of requests fail. Two configurations were measured back to back — 120 connections against a
151-connection server, then 280 against a 400-connection server — and **the bigger budget did not buy
throughput**: failures fell 30%, `QueuePool` timeouts fell 80%, and requests/second moved 1.9%. At
100 concurrent users every target is met with nothing failing, so the shape is a ceiling rather than
a slope. The remaining bound is not the connection budget, and
[that correction](#correction-d10-174-said-the-pool-was-the-constraint) is the substance of this
round. Details in [Why it fails](#why-it-fails-not-the-pool-alone-and-not-mysql).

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
  document with a *labelled* e-mail address, waits for extraction, then grants consent — re-reading
  the row and retrying on `409` because `Contract.version` is a `version_id_col` and the extraction
  worker bumps it in the transaction that writes the field rows. The address's local part is also
  made letters-only: a hex stamp can contain a nine-digit run that the extractor reads as a phone
  candidate, which is a defect of exactly the kind that silently invalidates a run — see
  [A harness defect](#a-harness-defect-worth-recording-the-seeded-address-could-be-read-as-a-phone).

## Deviations from the requirement's wording

| The requirement says | What this does | Why |
|---|---|---|
| scale `extraction-worker` to 4 replicas | scale the **`extractor`** service to 4 | there is no `extraction-worker` service; the worker's Compose service is named `extractor` (`docker-compose.yml`, `Dockerfile.backend`) |
| `docker compose up --scale extractor=4` | requires the `loadtest/compose.scale.yml` overlay | Compose refuses to scale a service that publishes a fixed host port, and the extractor publishes `127.0.0.1:9107` for Prometheus. The overlay drops that port for this run only; the shipped stack is untouched |
| "5 agent calls per replica" | **5 fixed agent users** in one population | the property under test is the agent route's latency under concurrency, and 5 users is what P2-K's own profile figure (100/500/5) means. 5-per-replica would have been 20 greenlets against 4 replicas, a number the requirement never states |
| the API serves 605 users | the API gets **worker processes, not replicas** | the API publishes a fixed port too, so `--scale api=2` fails for the same reason. The ceilings that bind (connection pool, anyio threadpool) are per *process*, so a worker is equivalent to a replica for this question and needs no proxy |
| extractor scan interval | `EXTRACTION_SCAN_POLL_INTERVAL_SECONDS=5` under the overlay | the shipped 900 s is an *idle* interval; a freshly booted replica that finds nothing sleeps fifteen minutes, so a scaled-pool smoke would measure patience rather than whether four replicas share one queue |
| Kafka | nothing to kill: `event_transport=none` | there is **no Kafka** in `backend/app` — the durable path is the transactional outbox (`outbox` table, `FOR UPDATE SKIP LOCKED` leases). The P2-L "kill the broker" drill has to target the outbox relay instead |
| MySQL as shipped | the overlay raises `--max-connections` to 400 | the shipped cap is 151 and the 120-connection configuration already reached 131 of it, so any larger pool would have traded `QueuePool limit` 500s for MySQL 1040s. `max-connections` is a **server start flag**, so changing it means recreating the container, not restarting the API |

The `-r 605` spawn rate also makes Locust print its own "rates above 100 cause issues" warning. It
spawned the full 605 without error, so the figure stands, but the ramp is unrealistic: real traffic
does not arrive all at once.

## Result: the gate fails at 605 users, twice, with two different budgets

Run A is the committed overlay — 6 uvicorn workers, `DB_POOL_SIZE=15` + `DB_MAX_OVERFLOW=5` = 120
connections, MySQL's shipped cap of 151. Run B is the same profile on the sized overlay — 8 workers,
25 + 10 = 280 connections, server cap 400. Both were verified live before measuring, in the API
process's own `cmdline` and environment and in `@@max_connections`; the configurations differ in
nothing else.

```
$ python loadtest/check_results.py loadtest/results/p2kA_stats.csv    # 6 workers, cap 151
route                        count  fail    p95 ms   target
upload: ingest contract       1049   109     25000     3000  SLOW
read: contracts list          3368   313     15000      500  SLOW
read: contract detail         1147   112     14000      500  SLOW
read: contract fields         1211   145     14000      500  SLOW
read: dashboard               1177   116     14000      500  SLOW
read: agent decisions          650    60     17000      500  SLOW
agent: decide channel           29     6     18000    15000  SLOW
exit 1

$ python loadtest/check_results.py loadtest/results/p2kB_stats.csv    # 8 workers, cap 400
route                        count  fail    p95 ms   target
upload: ingest contract       1190    51     18000     3000  SLOW
read: contracts list          3096   249     17000      500  SLOW
read: contract detail         1130    75     11000      500  SLOW
read: contract fields         1129    77     11000      500  SLOW
read: dashboard               1137   103     17000      500  SLOW
read: agent decisions          602    43     14000      500  SLOW
agent: decide channel           30     4     24000    15000  SLOW
exit 1
```

`check_results.py` returns `0` only if every route meets its target *and* nothing failed, so both of
these are recorded failures rather than passing figures with a caveat underneath them.

### Three quarters of the same variable

| | Run A — 6 workers, cap 151 | Run B — 8 workers, cap 400 | Change |
|---|---|---|---|
| Connection supply | 120 | 280 | +133% |
| Requests | 8,631 | 8,314 | −3.7% |
| Throughput | **70.75 req/s** | **72.12 req/s** | **+1.9%** |
| Failures | 861 (9.98%) | 602 (7.24%) | **−30%** |
| Answered `500` | 588 | 118 | **−80%** |
| No HTTP response | 273 | 484 | +77% |
| Aggregate p95 | 17,000 ms | 16,000 ms | −5.9% |
| Aggregate median | 1,700 ms | 2,000 ms | +18% |
| Upload p95 | 25,000 ms | 18,000 ms | −28% |
| Contracts-list p95 | 15,000 ms | 17,000 ms | +13% |
| Agent-decide p95 | 18,000 ms | 24,000 ms | +33% |
| `Max_used_connections` | 131 / 151 | 290 / 400 | — |

Read that table as the experiment it is. **More connections did not buy throughput.** They cut the
number of requests that were *answered* with a pool timeout from 588 to 118, which is what the
supply arithmetic predicted, and that is a real improvement in what a failure looks like. But the
aggregate median moved the wrong way (1.7 s → 2.0 s), four of seven routes got a **worse** tail, and
requests/second moved 1.9% — inside the run-to-run noise on this host (see
[the run history](#the-earlier-runs-on-this-host-and-why-the-baseline-no-longer-reproduces)). A pool
that was starved stopped being starved and the queue did not shorten, because the queue was not the
pool.

The 861 and 602 failure counts also do not have one cause, and the split is worth stating because
the headline number hides it. Run A: 588 requests were answered `500` after
`QueuePool limit of size 15 overflow 5` and 273 received no HTTP response at all. Run B: 118 were
answered `500` after `QueuePool limit of size 25 overflow 10` and 484 got no response. The API's own
log for run B holds **354** pool-timeout tracebacks and exactly **118** access-log lines with status
`500`, so at least 236 requests died waiting for a connection that never arrived and the rest are
connection-level drops this harness cannot attribute to a layer. Only 118 of run B's 602 failures
name a pool timeout; the other 484 are a symptom with no diagnosis yet, and calling all 602 "pool
timeouts" would be wrong.

## The earlier runs on this host, and why the baseline no longer reproduces

Five 605-user runs exist on this machine before the CPU runs below, all dated 2026-11-30, all
independently gated with `check_results.py` (the 100-user runs are the control C and run E, further
down). They are kept because the disagreement between them is itself a finding:

| Run (UTC) | Configuration | Requests | Throughput | Failures | p95 | Median |
|---|---|---|---|---|---|---|
| 01:17 | 6 workers, pool 15+5, cap 151 | 17,850 | **149.78 req/s** | 839 (4.7%) | 8,300 ms | 440 ms |
| 01:17-ish, earlier | 4 workers, pool 15+5, cap 151 | 10,295 | 89.51 req/s | 1,292 (12.5%) | 30,000 ms | 120 ms |
| 20:39 | 6 workers, pool 15+5, cap 151 | 10,580 | 86.42 req/s | 992 (9.4%) | 18,000 ms | 610 ms |
| 21:00 | 6 workers, pool 15+5, cap 151 (**run A**) | 8,631 | 70.75 req/s | 861 (10.0%) | 17,000 ms | 1,700 ms |
| 21:07 | 8 workers, pool 25+10, cap 400 (**run B**) | 8,314 | 72.12 req/s | 602 (7.2%) | 16,000 ms | 2,000 ms |

The first row is the figure this document originally recorded, and it does **not** reproduce. The
same committed overlay, on the same host, was run twice this evening — 21 minutes apart — and gave
86.42 and 70.75 req/s. The morning run gave 149.78. Throughput varies by a factor of two across the
same configuration, and the 4-worker run (89.51 req/s) is *faster* than both of tonight's 6-worker
runs, which no amount of connection arithmetic explains.

This is not reconciled, and pretending otherwise would be the exact error this file exists to
prevent. What can be said:

- The configurations were reproduced from git (`git show HEAD:loadtest/compose.scale.yml`) and
  verified live in the process command line and `@@max_connections`, so the variable is not the
  overlay.
- The database is *smaller* tonight (2,440 load-test contracts in tenant `p2k`) than during the
  earlier 6-worker measurement, which was taken against 4,057 rows — so a growing table is not the
  explanation either, and the cheaper dataset is the slower one.
- The shape is stable even where the magnitudes are not: every 605-user run fails, every route is
  SLOW, every route's median sits an order of magnitude below its p95, and every run's failures are
  pool timeouts plus connection drops. The verdict P2-K rests on — targets not met at 605 users —
  holds in all five, and every run taken after the baseline is worse than it on failures.
- What would discriminate the hypotheses — container CPU/memory quota changes, host contention from
  the other nineteen containers in the stack, or a Docker Desktop resource setting that moved
  between runs — is not recorded by anything in this repository, which is itself the gap.

**Until that is explained, quote the shape and not the absolute figure.** The committed baseline of
149.78 req/s is a real measurement of a real run, and it is not reproducible today even in the exact
configuration that produced it.

## Why it fails: not the pool alone, and not MySQL

1. **One uvicorn process is one set of ceilings.** `Dockerfile.backend` runs `uvicorn app.main:app`
   with no `--workers`, so out of the box there is one CPython process and one connection pool. Every
   business route is a sync `def` — only the two `/health` probes are async — so each in-flight
   request holds **one thread and one connection for its whole service time**. That is what made the
   very first attempt at this profile (one process, 20+10) collapse to 122 requests in 120 s.
2. **A saturated pool used to become a stalled thread.** With `pool_timeout` unset, a request that
   lost the race for a connection waited SQLAlchemy's 30-second default before being refused. That
   fix is in the tree (`db_pool_timeout_seconds`, 5 s) and every run above has it: a pool timeout is
   now a fast `500`, not a 30-second burial. The stalling is gone; the queueing is not.
3. **The offered rate is far above what this stack serves.** 605 users with 1–3 s of think time offer
   roughly 250–300 requests/second. Today's measurements serve 70–72. The gap is a factor of four,
   and adding 160 connections moved it 1.9% — so the connections were not the thing standing between
   this stack and 250 requests/second.
4. **MySQL was never the bottleneck, in any run.** During run B the server reported
   `Threads_running` = **3** and `Slow_queries` = **0**, with `Max_used_connections` at 290 of 400 —
   a high-water mark reached while the pool was being starved, not a server that refused work. The
   earlier claim that the cap was "next door" was correct as arithmetic (131 of 151 with 120
   connections supplied) and wrong as a diagnosis: a cap that is approached is not a cap that binds,
   and lifting it to 400 changed the failure mix without changing the throughput.

What is left, then, is concurrency this single 12-CPU host cannot carry: eight worker processes, 605
greenlets and nineteen containers competing for the same cores, with a median of 1.7–2.0 s on
requests whose service time is a few hundred milliseconds. That is a statement about the deployment,
not about a query.

## Correction: `D10-174` said the pool was the constraint

The decision record for the first round of this work concluded *"the ceiling is the connection pool
per process"* and *"MySQL is not the constraint — `Max_used_connections` topped out at 91 of 151."*
Both halves are now measured, and both are wrong, in different ways:

| `D10-174` said | What the sized run shows |
|---|---|
| the pool per process is the ceiling | 280 connections instead of 120: pool timeouts −80%, throughput +1.9%. The pool was a ceiling on *failure mode*, not on throughput |
| MySQL is not the constraint (91 of 151) | true of run B (`Threads_running` 3, `Slow_queries` 0) and beside the point: the 120-connection configuration reached 131 of 151, so the stock cap *would* have bound a pool sized to the offered rate |
| going past ~150 req/s needs more connections than one MySQL will hand out | the stack serves 70–72 req/s and more connections than one MySQL will hand out did not change it |

The four-worker judgement — from which the whole sizing argument was derived — was true of the
*supply* and false of the *cap*: 80 connections were indeed short, and that did not make 120 the
answer. The pool is a knob; it is not the lever.

## What changed in the tree

| Change | Where | Why |
|---|---|---|
| `db_pool_timeout_seconds: float = 5.0` (`gt=0, le=300`) | `backend/app/core/config.py` | a timeout is a *failure-mode* selector: five seconds refuses a request while the client is still waiting, thirty seconds buries it |
| `kwargs["pool_timeout"] = settings.db_pool_timeout_seconds` | `backend/app/db/session.py` | passed explicitly so SQLAlchemy's 30-second default cannot come back silently |
| `EXPECTED_NUMERIC_SETTINGS` 50 → 51 | `backend/tests/test_limit_guards.py` | the anti-vacuity pin on bounded numeric settings, kept honest |
| `api` runs `--workers 8`, `DB_POOL_SIZE=25`, `DB_MAX_OVERFLOW=10`, `DB_POOL_TIMEOUT_SECONDS=5` | `loadtest/compose.scale.yml` | the side of the comparison that was **measured**, not the side that was assumed sufficient |
| `mysql` gets `--max-connections=400`, charset flags repeated | `loadtest/compose.scale.yml` | Compose replaces a list `command` wholesale, so the two charset flags must be repeated or the server loses its character set |
| Extractor fixed port dropped, scan interval 5 s, pool capped at 4+0 | `loadtest/compose.scale.yml` | makes `--scale extractor=4` legal, the claim predicate observable, and stops four replicas holding 80 connections for a serial loop |
| `_STAMP_DIGITS_TO_LETTERS`, `_describe_blocker` / `_why_not_decidable` | `loadtest/locustfile.py` | the harness defects below |

## The connection budget

The budget is written down because MySQL's cap is a shared ceiling and the overlay changes it:

```
mysql      --max-connections=400
api        8 workers x (25 pool + 10 overflow) = 280
extractor  4 replicas x (4 pool + 0 overflow)  =  16
relay, scheduler, planner, expiry, scanner,
attention, pruner  x ~1 held each              =   7
                                                   ---
                                                   303  <= 400
```

Run B's `Max_used_connections` of 290 of 400 is that budget behaving: the API held its 280, the
workers held their handful, and the server had headroom. **The headroom bought nothing**, which is
the finding — a budget is a precondition for serving this profile, not a way of serving it.

The previous budget in this file was 132 ≤ 151, and the argument for six workers was that
8 × 20 = 160 would exceed the cap. That arithmetic was right. What it assumed — that the cap was the
reason the stack could not go faster — is what run B tests, and refutes.

## At 100 users every target is met

Run C, the same profile with 100 users for 60 s, is the control that makes the 605-user result a
ceiling rather than a broken stack:

```
$ python loadtest/check_results.py loadtest/results/p2kC_stats.csv    # 100 users, 60 s
route                        count  fail    p95 ms   target
upload: ingest contract        287     0      1300     3000  ok
read: contracts list           717     0       430      500  ok
read: contract detail          297     0        45      500  ok
read: contract fields          279     0        42      500  ok
read: dashboard                318     0       340      500  ok
read: agent decisions          159     0       140      500  ok
agent: decide channel            7     0      3800    15000  ok

all P2-K targets met
exit 0
```

2,064 requests, 35.77 req/s, zero failures, aggregate p95 660 ms, aggregate median 26 ms. This is
one of only two runs here that `check_results.py` passes — run E, below, is the other, at the same
user count — and it is the run P2-K's targets are met in.
The shape is worth reading too: uploads carry the only tail above its neighbours (median 490 ms,
p95 1.3 s) while the reads sit at 42–45 ms, so the routes are not uniformly expensive and the
upload path is the first thing to feel contention. Between 100 users and 605 the stack goes from
"every target met" to "nothing within a factor of twenty", with no configuration change in between
other than the pool increase that did not help.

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

## A harness defect worth recording: the seeded address could be read as a phone

The first attempt of the new round produced **zero requests**. The CSV's aggregate row read
`Aggregated,0` and the API's log for the whole two minutes held nothing but the seed polling
`GET /api/v1/contracts/5053/fields`. The cause was in this repository's own harness:

`_seed_contract` built its address from a twelve-character hex stamp, and a hex stamp can contain a
nine-digit run. `loadtest-3dd818393886@example.invalid` holds `818393886`, and
`app.workers.extractors._find_phone` reads any unlabelled 9–15 digit run as a *phone candidate* at
**0.75** — below the 0.8 review threshold, so it lands in `pending_review`, which `blocks_pipeline`,
which means the fields route reports `"blocking": 1` forever. `_decidable` never returns true, the
seed loop times out, and the profile exits before a single request is sent. Verified by decrypting
the row rather than inferring it: contract 5053, field `phone`, confidence `0.750`, unlabelled,
`blocking: 1`.

Two defects went with it, both in the reporting rather than the seeding:

- The timeout message blamed "the extraction worker is probably on its default 900 s scan interval",
  which was false every time it was read. It now quotes what the fields route actually reported —
  no field at all is the one case that *is* the extractor's fault, all fields accepted means
  extraction is not the blocker, and a blocking field is named with its confidence and status.
- An earlier version of this document described the seeded address as "labelled, therefore 0.95,
  therefore above the threshold". That was true of the label and false of the digits beside it, and
  the run it described was one nobody had managed to execute.

The fix maps each digit to a distinct letter (`str.maketrans("0123456789", "ghijklmnop")`), so the
stamp stays unique while being phone-shaped never; `customer_ref` keeps the raw hex so cleanup still
keys on `loadtest-`. The repair is proven live: contracts seeded after it were decided and the runs
above all sent requests at the documented rate.

## Where the CPU actually goes: runs D and E

Every run above measured MySQL and left the API's own CPU unrecorded, which is the gap that kept
the P2-K decision open. Runs D and E close it: `docker stats --no-stream` is appended to a log in
a loop with a three-second sleep while the profile runs, on run B's exact configuration (8
workers × (25 + 10), `--max-connections=400`, four extractors). A scrape of a 17-container stack
takes a couple of seconds itself, so the effective interval is closer to seven seconds and run D's
120 s holds 18 samples per container — enough for a mean, not for a percentile. The samples are
kept in `loadtest/results/p2kD_infra.txt` and `p2kE_infra.txt`, and the figures below are computed
from those files with the idle pre-run samples dropped (three for D, five for E).

| | Run D (605 users, 120 s) | Run E (100 users, 60 s) |
|---|---|---|
| Requests | 12,846 | 1,453 |
| Failures | **214 (1.67%)** | **0** |
| Throughput | **108.08 req/s** | 32.41 req/s |
| Median response | 1,800 ms | 19 ms |
| Aggregate p95 | 5,100 ms | 790 ms |
| API container CPU | **647–813%** (mean ≈716% of 1,200%) | 47–108% (mean ≈70%) |
| MySQL container CPU | 82–187% (mean ≈127%) | 12–28% (mean ≈17%) |
| Connections used | 291 of 400, none refused | — |
| `check_results.py` | **exit 1**, every route slow | **exit 0**, all targets met |

Per-route at 605 users: upload p95 11,000 ms (target 3,000), contracts list 7,400, dashboard 4,700,
agent decisions 4,500, contract detail 3,000, fields 3,100, agent decide 16,000 (target 15,000).

**The decisive arithmetic is CPU per request.** At 100 users the API spends 0.70 cores to serve
32.41 req/s, which is **≈22 ms of CPU per request**. At 605 users it spends 7.16 cores to serve
108.08 req/s, which is **≈66 ms per request** — a 3.0× inflation on the same routes with the same
19–22 KB payloads. MySQL's share moves in step, 5 ms → 12 ms. The work did not get three times more
expensive; the process did. Eight uvicorn processes running sync handlers through AnyIO's default
40-thread pool put roughly forty runnable threads on each GIL once 605 users were in flight, and
that is where the extra 44 ms of CPU went. This is an inference from the inflation, not a profile —
no sampler was run — but it is the only reading that fits both points.

## The deployment decision these numbers force

- **A pooler is refused.** Its entire effect is connection supply. Run D used 291 of 400 connections
  with `Connection_errors_max_connections` 0 and no cap error, and run B had already shown +133%
  connections buying +1.9% throughput. A pooler can only add a hop in front of a request that is
  already CPU-bound on this box.
- **Raising the cap is refused**, for the second time, now on CPU evidence as well as throughput.
- **"More hosts" is no longer the obvious survivor**, which is a change from `D10-177`. Hosts
  divide the *users*; they do not reduce the threads each process runs, so the inflation follows
  the process and would have to be outrun by adding hosts faster than concurrency grows.
- **What survives is the cost of concurrency itself** — asynchronous handlers, or few enough threads
  per process that no GIL carries forty runnable ones. That is a code or worker-topology change, and
  it has not been measured yet.

**The next experiment, and it is cheap.** Run 605 users at `--workers 16` with the pool at 15 + 5
(16 × 20 = 320 ≤ 400). If CPU per request falls toward the 22 ms measured at 100 users, the
GIL-contention reading is confirmed and the fix is concurrency without threads. If it stays near
66 ms, the cost is intrinsic and the answer is genuinely more vCPU. Until one of those runs exists,
the ceiling stays recorded rather than explained, and this file claims no cause it has not measured.

## What this does not prove

- **Login throughput** — one token is shared for the whole run, by design.
- **Extraction throughput** — the extraction path is exercised by the four-replica smoke above, not
  by the 605-user profile, which never uploads a document to the extraction queue.
- **Behaviour past two minutes** — pool recycling (`DB_POOL_RECYCLE_SECONDS`, 1800 s), token refresh
  under sustained load and any slow memory growth are all outside these runs.
- **Reproducibility of the absolute figure** — as the run-history table shows, one configuration
  spans 149.78, 89.51, 86.42, 70.75 and 72.12 req/s on this host within a single day, and a second
  session put the eight-worker overlay at 108.08 (run D). Every conclusion here is drawn from a
  *comparison made within one session* — A against B, C as the control, D against E for the CPU
  reading — never from an absolute number.
- **Anything about a different machine** — these are one host's numbers: 12 CPUs, Docker 29.8.1 /
  Compose v5.5.1, `locust==2.32.5`.
- **A passing gate at 605 users.** The targets are not met: `check_results.py` exits non-zero for
  three of the five runs (A, B and D) and zero for both 100-user controls (C and E). The 605-user
  failure is the finding; the controls are what rule out a broken harness.

## Reproducing it

```bash
# 1. run A: the committed overlay, on the shipped MySQL cap
docker compose -f docker-compose.yml -f loadtest/compose.scale.yml up -d --scale extractor=4
LOAD_TENANT=... LOAD_EMAIL=... LOAD_PASSWORD=... \
  python -m locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \
         --headless -u 605 -r 605 -t 120s --csv loadtest/results/p2kA

# 2. run B: the sized overlay. `max-connections` is a server start flag, so the
#    MySQL container must be RECREATED, not restarted.
docker compose down
docker compose -f docker-compose.yml -f loadtest/compose.scale.yml up -d --scale extractor=4
LOAD_TENANT=... LOAD_EMAIL=... LOAD_PASSWORD=... \
  python -m locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \
         --headless -u 605 -r 605 -t 120s --csv loadtest/results/p2kB

# 3. the gates: exit 0 only if every route met its target and nothing failed
python loadtest/check_results.py loadtest/results/p2kA_stats.csv   # exit 1
python loadtest/check_results.py loadtest/results/p2kB_stats.csv   # exit 1

# 4. the control: 100 users, 60 s — this one exits 0
LOAD_UPLOAD_USERS=17 LOAD_READ_USERS=80 LOAD_AGENT_USERS=3 \
LOAD_TENANT=... LOAD_EMAIL=... LOAD_PASSWORD=... \
  python -m locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \
         --headless -u 100 -r 100 -t 60s --csv loadtest/results/p2kC

# 5. run D: run B's configuration again, this time recording container CPU. The sampler is a
#    shell loop; stop it with `kill %1` once Locust has exited.
( while :; do docker stats --no-stream \
    --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' >> loadtest/results/p2kD_infra.txt; \
    sleep 3; done ) &
LOAD_TENANT=... LOAD_EMAIL=... LOAD_PASSWORD=... \
  python -m locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \
         --headless -u 605 -r 605 -t 120s --csv loadtest/results/p2kD
kill %1
python loadtest/check_results.py loadtest/results/p2kD_stats.csv   # exit 1

# 6. run E: the same sampler at 100 users, with no class overrides — so the profile's own
#    `fixed_count` totals 605 against `-u 100` and Locust spawns a different mix than run C's.
#    CPU per request is the mean API `CPUPerc` over the loaded samples, converted to cores (the
#    percentage is a share of 12 vCPU), divided by the run's request total:
#    7.16 cores / 12,846 = 66 ms against 0.70 cores / 1,453 = 22 ms.
LOAD_TENANT=... LOAD_EMAIL=... LOAD_PASSWORD=... \
  python -m locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \
         --headless -u 100 -r 100 -t 60s --csv loadtest/results/p2kE

# 7. the four-replica claim, without Locust
python loadtest/scale_smoke.py
```

No credential is committed: `_credentials()` reads `LOAD_TENANT` / `LOAD_EMAIL` / `LOAD_PASSWORD`
from the environment and refuses to run without them, and the account used here was created with
`create-admin --tenant-slug p2k` with its password read from stdin.

`LOAD_UPLOAD_USERS` / `LOAD_READ_USERS` / `LOAD_AGENT_USERS` override the 100/500/5 counts so a
smoke-sized run can be taken first — and are read **at import**, so exporting them in one shell and
running the full profile in the next silently measures the smoke profile instead. That happened
here once, and the run it produced (2,143 requests, 0 failures, upload p95 1.3 s) was nearly
reported as a passing 605 until the request counts were checked against `-u`. Run C is *not* that
mistake: it is a deliberate 100-user run, and its `-u` matches its counts.

## Cleanup

Every child table (`extracted_fields`, `agent_decisions`, `notifications`, `customer_responses`,
`escalations`) declares `ondelete="CASCADE"` on its contract foreign key, so deleting the contracts
takes the rest with them. The outbox is **not** prefix-deletable, and an earlier draft of this
section said it was: `SELECT COUNT(*) FROM outbox WHERE payload LIKE '%loadtest-%'` returns **0**,
because the payload carries the contract's UUID rather than its `customer_ref`. Scope it by tenant
instead.

```sql
SET @tid = (SELECT id FROM tenants WHERE slug = 'p2k');
DELETE FROM refresh_tokens WHERE tenant_id = @tid;   -- users are referenced, not cascaded
DELETE FROM outbox        WHERE tenant_id = @tid;
DELETE FROM contracts     WHERE tenant_id = @tid;    -- children go with it
DELETE FROM users         WHERE tenant_id = @tid;
DELETE FROM tenants       WHERE id = @tid;
```

Measured on the disposable tenant: 1,849 contracts — every one of them a `loadtest-` ref — and the
same number of outbox rows left the database, while `acme` kept its 17 contracts, 3 users and 5,051
outbox rows untouched. On a disposable stack, `docker compose down -v` is cheaper and leaves nothing
behind; the statements above are for a stack whose other tenants matter.

Finally, **restore the shipped stack**: the overlay raises the MySQL cap and the API worker count, so
a machine left on it is not running what this repository ships. `docker compose down` followed by a
plain `docker compose up -d` puts it back.
