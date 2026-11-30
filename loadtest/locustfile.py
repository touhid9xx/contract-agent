"""The P2-K load profile: 100 concurrent uploads, 500 reads, 5 agent calls.

Run it against a stack that is already up (``docs/load-test-results.md`` records
what this produced on the reference machine)::

    LOAD_TENANT=acme LOAD_EMAIL=... LOAD_PASSWORD=... \\
      locust -f loadtest/locustfile.py --host http://127.0.0.1:8000 \\
             --headless -u 605 -r 605 -t 120s --csv loadtest/results/p2k

    python loadtest/check_results.py loadtest/results/p2k_stats.csv

Five decisions are worth stating, because each one changes what the numbers mean.

**One login, not 605.** ``POST /api/v1/auth/login`` verifies an Argon2id hash,
which is deliberately expensive. 605 simultaneous logins would spend the run
measuring the KDF instead of the routes under test, and would queue behind the
same 40-thread pool the reads need. The harness therefore authenticates once in
``test_start`` and shares the token; a 401 re-authenticates exactly once, and
every later greenlet sees the fresh token and reuses it rather than piling on
(``_Token.refresh``). The cost is that these numbers say nothing about login
throughput — that route is measured elsewhere, with its throttle.

**Fixed counts, not weights.** ``fixed_count`` makes the three populations the
exact figures P2-K names (100 / 500 / 5). ``weight`` would only give a ratio that
approximates them once ``-u`` is chosen, and a run with the wrong ``-u`` would
silently measure a different profile while still looking correct.

**Think time is part of the profile.** "Concurrent users" is the usual meaning:
605 greenlets resident at once, each looping with a dwell time between requests
(1–3 s reads, 1–3 s uploads, 2–4 s agent). Zero dwell would instead measure
saturation — the queue depth the API reaches when nothing thinks — which is a
different (and much harsher) experiment than the acceptance criteria describe.

**Unique ``customer_ref`` per upload.** Ingestion is idempotent on a per-tenant
SHA-256, so a repeated body is answered with 409 by design. A ``loadtest-<hex>``
suffix keeps each upload a distinct row *and* makes the rows this run created
identifiable for cleanup (see the docs for the two statements).

**Reads are several routes, not one.** The dashboard aggregates ~10 ``COUNT``s in
one render, so a pooled read p95 would hide it behind the cheap list route. Every
read is labelled ``read: …`` and ``check_results.py`` requires *each* one to meet
the 500 ms bound, which is stricter than a pooled figure.
"""

from __future__ import annotations

import os
import random
import threading
import time
import uuid
from collections import deque
from datetime import date, timedelta
from typing import Any
from urllib.parse import urlencode

import requests
from locust import HttpUser, between, events, task
from locust.env import Environment

#: Paths, relative to ``--host``. Named so a rename in ``backend/app/api/v1`` is a
#: one-line fix rather than a hunt; ``tests/test_frontend_routes.py`` is the guard
#: that the *frontend* stays in step, and this file is the load-test equivalent.
LOGIN_PATH = "/api/v1/auth/login"
CONTRACTS_PATH = "/api/v1/contracts"
DOCUMENT_PATH = "/api/v1/contracts/document"
DASHBOARD_PATH = "/api/v1/dashboard"
DECISIONS_PATH = "/api/v1/agent/decisions"

#: The fixture document the agent population is seeded from. A *labelled* address
#: is deliberate: ``app.workers.extractors`` scores a labelled e-mail 0.95 and an
#: unlabelled one 0.85, and only the higher score clears the default review
#: threshold. An unlabelled address would land in ``pending_review``, which
#: ``blocks_pipeline``, and every seeded decision would be a 409 — a harness that
#: reported policy working as a failure.
SEED_DOCUMENT = (
    "LOAD TEST FIXTURE — not a real contract, and not customer data.\n"
    "This document exists so the P2-K profile has a decidable contract.\n"
    "Email: {address}\n"
)

#: The seeded address's local part is made **letters-only** before it is used. A hex
#: stamp can contain a nine-digit run — ``loadtest-3dd818393886@`` holds ``818393886``
#: — and ``app.workers.extractors._find_phone`` reads any unlabelled nine-to-fifteen
#: digit run as a *phone candidate* at 0.75. That is below the review threshold, so
#: the row lands in ``pending_review``, which ``blocks_pipeline``: the seeded contract
#: can never be decided on, ``_discover_eligible`` gives up, and the profile exits
#: before sending a single request. Measured once, on this machine: contract 5053,
#: ``phone`` 0.750 unlabelled, ``blocking: 1``, and 120 seconds of nothing but the
#: seed's own polling of ``/contracts/5053/fields``. Mapping each digit to a distinct
#: letter keeps the stamp unique while making it phone-shaped never.
#: ``customer_ref`` keeps the raw hex, so cleanup still keys on the ``loadtest-``
#: prefix and the two identifiers stay recognisably the same run.
_STAMP_DIGITS_TO_LETTERS = str.maketrans("0123456789", "ghijklmnop")

#: How long to wait for the extraction worker to turn that document into an
#: auto-accepted field, and how often to look. Bounded because the worker's scan
#: interval is a deployment setting: 900 s by default, 5 s under
#: ``loadtest/compose.scale.yml``. A hard failure with the reason beats a run that
#: hangs for fifteen minutes and then reports nonsense.
SEED_TIMEOUT_SECONDS = float(os.getenv("LOAD_SEED_TIMEOUT_SECONDS", "120"))
SEED_POLL_SECONDS = float(os.getenv("LOAD_SEED_POLL_SECONDS", "2"))

#: How many times to re-read the contract and re-try consent when the row moved
#: under us. ``Contract.version`` is a SQLAlchemy ``version_id_col``, so *any*
#: update bumps it — including the extraction worker stamping
#: ``extraction_attempted_at`` in the transaction that writes the field rows this
#: seed just waited for. The upload's own version is therefore always stale by the
#: time consent is attempted, and one re-read is the normal path rather than the
#: exceptional one. Bounded so a genuinely contended row fails loudly.
SEED_CONSENT_ATTEMPTS = int(os.getenv("LOAD_SEED_CONSENT_ATTEMPTS", "3"))

#: The profile P2-K specifies. Overridable so a smoke-sized run can be taken
#: before committing to 605 greenlets on a small machine.
UPLOAD_USERS = int(os.getenv("LOAD_UPLOAD_USERS", "100"))
READ_USERS = int(os.getenv("LOAD_READ_USERS", "500"))
AGENT_USERS = int(os.getenv("LOAD_AGENT_USERS", "5"))

#: Prefix on every ``customer_ref`` this profile writes, so the rows are both
#: distinct and attributable to a load run rather than to real ingestion.
REF_PREFIX = "loadtest-"

#: Contract ids seen by the read population, newest last. Bounded because a
#: load run creates thousands of contracts and an unbounded pool would only ever
#: be read from its tail anyway.
_IDS: deque[int] = deque(maxlen=256)

#: Contracts the agent population may decide on. A decision is refused (409) for
#: any contract that is closed, has no consent, or has a field awaiting review, so
#: this is resolved once at ``test_start`` instead of being guessed per request.
_ELIGIBLE: list[int] = []

_HOST = os.getenv("LOAD_HOST", "http://127.0.0.1:8000")


class _MissingCredentials(RuntimeError):
    """Raised before a user is spawned, so the run fails loudly and immediately."""


def _credentials() -> tuple[str, str, str]:
    """The real account the profile authenticates as, from the environment.

    Not read from ``.env``: the profile has to run against whatever stack
    ``--host`` points at, and silently borrowing the local development account
    would make a run against a different deployment authenticate as the wrong
    principal (or, worse, succeed for the wrong reason).
    """
    tenant = os.getenv("LOAD_TENANT", "")
    email = os.getenv("LOAD_EMAIL", "")
    secret = os.getenv("LOAD_PASSWORD", "")
    if not (tenant and email and secret):
        raise _MissingCredentials(
            "LOAD_TENANT, LOAD_EMAIL and LOAD_PASSWORD must be set: this profile "
            "authenticates as a real user of the stack under test, and a "
            "hard-coded account would be a committed credential."
        )
    return tenant, email, secret


class _Token:
    """The single access token the whole run shares.

    Access tokens live 15 minutes by default, so a longer run would otherwise
    start 401ing halfway through and report the tail as failures. ``refresh``
    takes the token the caller believed in: the first greenlet to notice the
    expiry logs in, and every greenlet that queued behind it sees the value has
    already changed and returns it without a second login.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = ""

    @property
    def value(self) -> str:
        return self._value

    def refresh(self, stale: str | None = None) -> str:
        with self._lock:
            if stale is not None and self._value and self._value != stale:
                return self._value
            tenant, email, secret = _credentials()
            response = requests.post(
                _HOST + LOGIN_PATH,
                json={"tenant": tenant, "email": email, "password": secret},
                timeout=30,
            )
            if response.status_code != 200:
                raise _MissingCredentials(
                    f"login failed with {response.status_code}: set LOAD_TENANT, "
                    "LOAD_EMAIL and LOAD_PASSWORD to an account that can log in"
                )
            self._value = str(response.json()["access_token"])
            return self._value


TOKEN = _Token()


class _AuthedUser(HttpUser):
    """A user that carries the shared token and survives its expiry.

    ``abstract = True`` keeps this base out of the population: locust spawns only
    concrete subclasses, and without the flag the base would be spawned too with
    no tasks (an error at collection time).
    """

    abstract = True

    def call(self, method: str, path: str, name: str, **kwargs: Any) -> Any:
        """One request, retried once against a fresh token if the old one expired."""
        token = TOKEN.value or TOKEN.refresh()
        headers = {"Authorization": f"Bearer {token}"}
        response = self.client.request(method, path, headers=headers, name=name, **kwargs)
        if response.status_code == 401:
            headers = {"Authorization": f"Bearer {TOKEN.refresh(stale=token)}"}
            response = self.client.request(method, path, headers=headers, name=name, **kwargs)
        return response


class UploadUser(_AuthedUser):
    """100 concurrent ingestions: the write path, including its outbox row."""

    fixed_count = UPLOAD_USERS
    wait_time = between(1, 3)

    @task
    def ingest(self) -> None:
        start = date.today() + timedelta(days=30)
        payload = {
            "customer_ref": f"{REF_PREFIX}{uuid.uuid4().hex[:16]}",
            "start_date": start.isoformat(),
            "end_date": (start + timedelta(days=365)).isoformat(),
            "timezone": "UTC",
        }
        with self.call(
            "POST", CONTRACTS_PATH, "upload: ingest contract", json=payload, catch_response=True
        ) as response:
            if response.status_code != 201:
                response.failure(f"expected 201, got {response.status_code}")


class ReadUser(_AuthedUser):
    """500 concurrent readers over the four screens that do the most reading."""

    fixed_count = READ_USERS
    wait_time = between(1, 3)

    @task(5)
    def list_contracts(self) -> None:
        with self.call(
            "GET", f"{CONTRACTS_PATH}?limit=50", "read: contracts list", catch_response=True
        ) as response:
            if response.status_code != 200:
                response.failure(f"expected 200, got {response.status_code}")
                return
            for item in response.json().get("items", []):
                _IDS.append(int(item["id"]))

    @task(2)
    def dashboard(self) -> None:
        with self.call("GET", DASHBOARD_PATH, "read: dashboard", catch_response=True) as response:
            if response.status_code != 200:
                response.failure(f"expected 200, got {response.status_code}")

    @task(2)
    def contract_detail(self) -> None:
        if not _IDS:
            self.list_contracts()
            return
        contract_id = _IDS[random.randrange(len(_IDS))]
        with self.call(
            "GET", f"{CONTRACTS_PATH}/{contract_id}", "read: contract detail", catch_response=True
        ) as response:
            if response.status_code != 200:
                response.failure(f"expected 200, got {response.status_code}")

    @task(2)
    def contract_fields(self) -> None:
        if not _IDS:
            self.list_contracts()
            return
        contract_id = _IDS[random.randrange(len(_IDS))]
        with self.call(
            "GET",
            f"{CONTRACTS_PATH}/{contract_id}/fields",
            "read: contract fields",
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                response.failure(f"expected 200, got {response.status_code}")

    @task(1)
    def agent_decisions(self) -> None:
        with self.call(
            "GET", f"{DECISIONS_PATH}?limit=20", "read: agent decisions", catch_response=True
        ) as response:
            if response.status_code != 200:
                response.failure(f"expected 200, got {response.status_code}")


class AgentUser(_AuthedUser):
    """5 concurrent agent calls: the policy run that appends a decision row."""

    fixed_count = AGENT_USERS
    wait_time = between(2, 4)

    @task
    def decide(self) -> None:
        contract_id = _ELIGIBLE[random.randrange(len(_ELIGIBLE))]
        with self.call(
            "POST",
            DECISIONS_PATH,
            "agent: decide channel",
            json={"contract_id": contract_id},
            catch_response=True,
        ) as response:
            if response.status_code != 201:
                response.failure(f"expected 201, got {response.status_code}")


def _decidable(host: str, headers: dict[str, str], contract_id: int) -> bool:
    """Ask the real route whether this contract can be decided on, and read the code."""
    response = requests.post(
        f"{host}{DECISIONS_PATH}", headers=headers, json={"contract_id": contract_id}, timeout=30
    )
    if response.status_code == 201:
        return True
    if response.status_code == 409:
        return False
    response.raise_for_status()
    return False


def _describe_blocker(field: dict[str, Any]) -> str:
    """One blocking field, from the fields route's own summary.

    ``field_name`` and ``status`` say *what* is holding the pipeline, and the
    confidence says whether the extractor was unsure (below the review threshold)
    or sure and unaccepted (a human decision outstanding). ``review_reason`` is
    included when present because it is the closest thing to a cause the route
    will disclose — it never carries the value.
    """
    confidence = float(field["confidence"])
    described = f"{field['field_name']} {confidence:.3f} {field['status']}"
    reason = field.get("review_reason")
    return f"{described} ({reason})" if reason else described


def _why_not_decidable(fields: list[dict[str, Any]]) -> str:
    """Name the blocker the fields route reported, instead of guessing at one.

    The first version of this harness attributed every seed timeout to the
    extractor's 900 s scan interval. That diagnosis was wrong the first time it
    was ever read: extraction had finished within seconds, and the contract was
    held by a ``pending_review`` phone candidate scored 0.75 out of the digits
    inside the seeded address. A message that names the wrong setting is worse
    than no message, so this reads the payload the poll loop already fetched.
    """
    blocking = [item for item in fields if item.get("blocks_pipeline")]
    if not fields:
        return (
            "the route reports no extracted field at all, which is the one case that "
            "is the extraction worker's fault: check that it is running, and how long "
            "EXTRACTION_SCAN_POLL_INTERVAL_SECONDS is"
        )
    if not blocking:
        return "every extracted field is accepted, so extraction is not the blocker"
    return "blocking: " + "; ".join(_describe_blocker(item) for item in blocking)


def _seed_contract(host: str, headers: dict[str, str]) -> int | None:
    """Ingest one document, wait for extraction, grant consent, return its id.

    Three steps, all over HTTP, so the profile seeds through the same routes a
    person would and needs no database driver: upload a document, wait for the
    extraction worker to produce an auto-accepted email, then record consent.

    The document is a fixture, not a real contract, and the address is in the
    RFC 2606 reserved ``.invalid`` domain so a stray reminder can never leave the
    building. Returns ``None`` when the worker never produced an approved contact
    value in time — a ``pending_review`` field blocks the pipeline, so there is
    nothing to decide on yet.
    """
    stamp = uuid.uuid4().hex[:12]
    start = date.today()
    address = f"loadtest-{stamp.translate(_STAMP_DIGITS_TO_LETTERS)}@example.invalid"
    body = SEED_DOCUMENT.format(address=address).encode("utf-8")
    query = urlencode(
        {
            "customer_ref": f"{REF_PREFIX}seed-{stamp}",
            "start_date": start.isoformat(),
            "end_date": (start + timedelta(days=365)).isoformat(),
            "timezone": "UTC",
        }
    )
    created = requests.post(
        f"{host}{DOCUMENT_PATH}?{query}",
        headers={**headers, "Content-Type": "application/octet-stream"},
        data=body,
        timeout=30,
    )
    if created.status_code != 201:
        print(f"seed: document upload answered {created.status_code}: {created.text[:200]}")
        return None
    summary = created.json()
    contract_id = int(summary["id"])

    # Poll rather than sleep: the extractor's scan interval is a deployment
    # setting (900 s by default, 5 s under ``loadtest/compose.scale.yml``), so a
    # fixed sleep would either be far too long or race a slow first scan.
    deadline = time.monotonic() + SEED_TIMEOUT_SECONDS
    #: The last fields answer seen, kept so the timeout message can quote it
    #: rather than assume what stopped the seed.
    observed: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        fields = requests.get(
            f"{host}{CONTRACTS_PATH}/{contract_id}/fields", headers=headers, timeout=30
        )
        fields.raise_for_status()
        payload = fields.json()
        observed = payload.get("fields", [])
        approved_email = any(
            item["field_name"] == "email" and item["status"] in {"approved", "auto_accepted"}
            for item in observed
        )
        if approved_email and payload.get("blocking", 0) == 0:
            break
        time.sleep(SEED_POLL_SECONDS)
    else:
        print(
            f"seed: contract {contract_id} was not decidable within "
            f"{SEED_TIMEOUT_SECONDS:.0f}s — {_why_not_decidable(observed)}"
        )
        return None

    # Consent is a full replacement guarded by an optimistic version check, and the
    # version the upload handed back is already stale: the extraction worker's stamp
    # is an UPDATE on the same row, so ``version_id_col`` bumped it while this seed
    # was polling. Re-read the row and retry, rather than guessing the new value.
    for attempt in range(1, SEED_CONSENT_ATTEMPTS + 1):
        current = requests.get(f"{host}{CONTRACTS_PATH}/{contract_id}", headers=headers, timeout=30)
        if current.status_code != 200:
            print(
                f"seed: re-reading contract {contract_id} answered "
                f"{current.status_code}: {current.text[:200]}"
            )
            return None
        consented = requests.put(
            f"{host}{CONTRACTS_PATH}/{contract_id}/consent",
            headers=headers,
            json={
                "consent_email": True,
                "consent_sms": False,
                "consent_voice": False,
                "do_not_contact": False,
                "version": int(current.json()["version"]),
            },
            timeout=30,
        )
        if consented.status_code == 200:
            return contract_id
        if consented.status_code != 409:
            print(f"seed: consent answered {consented.status_code}: {consented.text[:200]}")
            return None
        # A concurrent writer committed between the read and the write. Back off
        # briefly so a contended row is not retried inside the same microsecond.
        print(f"seed: consent conflicted on attempt {attempt}/{SEED_CONSENT_ATTEMPTS}; re-reading")
        time.sleep(SEED_POLL_SECONDS)

    print(
        f"seed: consent for contract {contract_id} still conflicted after "
        f"{SEED_CONSENT_ATTEMPTS} attempts; another writer keeps updating the row"
    )
    return None


def _discover_eligible(host: str, token: str, wanted: int = 2) -> list[int]:
    """Find contracts the decision policy will actually accept.

    A 409 is the policy working, not a failure, so a population that decided on
    arbitrary contracts would report refusals as errors and measure nothing. This
    probes the most recent contracts once, at start-up, and keeps the ones the
    policy accepted. Set ``LOAD_AGENT_CONTRACT_IDS`` (comma-separated) to skip the
    probe entirely; the discovered ids can be reused for later runs.
    """
    override = os.getenv("LOAD_AGENT_CONTRACT_IDS", "").strip()
    if override:
        return [int(part) for part in override.split(",") if part.strip()]

    headers = {"Authorization": f"Bearer {token}"}
    listing = requests.get(f"{host}{CONTRACTS_PATH}?limit=50", headers=headers, timeout=30)
    listing.raise_for_status()
    eligible: list[int] = []
    for item in listing.json().get("items", []):
        contract_id = int(item["id"])
        if _decidable(host, headers, contract_id):
            eligible.append(contract_id)
            if len(eligible) >= wanted:
                return eligible

    # Nothing in the deployment is decidable yet — the common case on a fresh
    # stack, where every existing contract predates any consent being recorded.
    # Seed the shortfall so a first run needs no manual preparation.
    while len(eligible) < wanted:
        seeded = _seed_contract(host, headers)
        if seeded is None:
            break
        if _decidable(host, headers, seeded):
            eligible.append(seeded)
    return eligible


@events.test_start.add_listener
def _prepare(environment: Environment, **_kwargs: object) -> None:
    """Authenticate once and resolve the agent population's contracts."""
    global _HOST
    if environment.host:
        _HOST = environment.host
    token = TOKEN.refresh()
    try:
        _ELIGIBLE[:] = _discover_eligible(_HOST, token)
    except requests.RequestException as exc:  # pragma: no cover - operator error path
        raise SystemExit(f"could not reach {_HOST}{DECISIONS_PATH}: {exc}") from exc
    if not _ELIGIBLE:
        raise SystemExit(
            "no contract in this deployment can be decided on, and seeding one did "
            "not work either: every candidate is closed, unconsented, or awaiting "
            "field review. The cause is printed above — read it rather than assuming "
            "a slow extractor: only a seed that saw *no* field at all is waiting on "
            "the extraction scan interval, and the fix for that is to bring the "
            "stack up with ``loadtest/compose.scale.yml``. Set "
            "LOAD_AGENT_CONTRACT_IDS to skip both the probe and the seed."
        )
    print(
        f"load profile: {UPLOAD_USERS} uploads, {READ_USERS} reads, {AGENT_USERS} agent — "
        f"deciding on contracts {_ELIGIBLE}"
    )
