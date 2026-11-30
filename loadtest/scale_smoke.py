"""Smoke the deployment after scaling the extractor to four replicas.

    docker compose -f docker-compose.yml -f loadtest/compose.scale.yml \\
                   up -d --no-deps --scale extractor=4 extractor

    python loadtest/scale_smoke.py

P2-K asks for two things: the scaled stack boots, and it still does the work. A
boot check alone proves only that four processes started — the interesting claim
is that four processes *share one queue* without triplicating the work, so this
ingests four documents and then requires every one of them to be extracted.

The per-replica split is read from each replica's own ``/metrics`` listener
inside its container. ``contracts_extracted_total`` is a per-process counter (the
whole point of the per-worker listeners), so the four containers' values are
disjoint and the number that comes out the other side is how the work was
actually distributed — the sum must equal the number of documents ingested, and
no document may be claimed twice.

Credentials come from the environment, never from ``.env``: the smoke runs
against whatever ``LOAD_HOST`` names, and borrowing the local development account
would authenticate as the wrong principal against a different deployment.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

import requests

HOST = os.getenv("LOAD_HOST", "http://127.0.0.1:8000")
PROJECT = os.getenv("LOAD_COMPOSE_PROJECT", "contract-agent")
SERVICE = os.getenv("LOAD_EXTRACTOR_SERVICE", "extractor")
REPLICAS = int(os.getenv("LOAD_EXTRACTOR_REPLICAS", "4"))
DOCUMENTS = int(os.getenv("LOAD_SMOKE_DOCUMENTS", str(REPLICAS)))

#: The counter the extractor writes and no other worker does. Summed over its
#: ``outcome`` labels, so a replica that leased a document and found no text still
#: counts as work done while still failing the "extracted" assertion below.
EXTRACTED_SERIES = "contracts_extracted_total"

#: Seconds. The overlay shortens the scan interval to 5 s, so a replica normally
#: answers on the first or second tick; the deadline is for the slow case (a cold
#: image, a busy machine), not for the shipped 900 s default.
DEADLINE_SECONDS = 180


def need(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {message}")


def _replica_metrics(container: str) -> dict[str, float] | None:
    """One replica's counters, or ``None`` when this host cannot reach Docker.

    ``docker exec`` rather than a host port: the scale overlay drops the
    extractor's published port so ``--scale`` is legal at all, and three of four
    replicas would be unscraped even if it did not. Python is already in the
    image, so no extra tool has to be installed to ask a replica what it did.
    """
    script = (
        "import urllib.request;"
        "print(urllib.request.urlopen('http://127.0.0.1:9101/metrics', timeout=10)"
        ".read().decode())"
    )
    try:
        completed = subprocess.run(
            ["docker", "exec", container, "python", "-c", script],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    counted: dict[str, float] = {}
    for line in completed.stdout.splitlines():
        if not line.startswith(EXTRACTED_SERIES):
            continue
        name, _, value = line.rpartition(" ")
        try:
            outcome = name.split('outcome="', 1)[1].split('"', 1)[0]
        except IndexError:
            outcome = "(unlabelled)"
        counted[outcome] = counted.get(outcome, 0.0) + float(value)
    return counted


def _distribution() -> dict[str, dict[str, float]] | None:
    """Every replica's counters, or ``None`` if no replica answered."""
    found: dict[str, dict[str, float]] = {}
    for index in range(1, REPLICAS + 1):
        container = f"{PROJECT}-{SERVICE}-{index}"
        counted = _replica_metrics(container)
        if counted is not None:
            found[container] = counted
    return found or None


def main() -> int:
    tenant = os.environ["LOAD_TENANT"]
    email = os.environ["LOAD_EMAIL"]
    secret = os.environ["LOAD_PASSWORD"]

    ready = requests.get(f"{HOST}/health/ready", timeout=10)
    need(ready.status_code == 200, f"/health/ready -> {ready.status_code}")
    print(f"PASS readiness {ready.status_code}")

    login = requests.post(
        f"{HOST}/api/v1/auth/login",
        json={"tenant": tenant, "email": email, "password": secret},
        timeout=30,
    )
    need(login.status_code == 200, f"login -> {login.status_code}")
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    print("PASS login")

    # A baseline, because the counters are cumulative for the life of the process:
    # a replica that has been up for an hour already reports everything it ever
    # extracted. Only the difference caused by this smoke is evidence about this
    # smoke.
    before = _distribution()

    created: list[int] = []
    for index in range(DOCUMENTS):
        tag = uuid.uuid4().hex[:12]
        body = (
            f"Service agreement {tag}\n"
            f"Email: scale{index}.{tag}@example.com\n"
            f"Start date: 2026-01-15\n"
            f"End date: 2027-01-14\n"
            f"Contract value: GBP 12,000.00\n"
        ).encode()
        response = requests.post(
            f"{HOST}/api/v1/contracts/document",
            params={"customer_ref": f"scale-smoke-{index}-{tag}"},
            data=body,
            headers={**headers, "Content-Type": "text/plain"},
            timeout=60,
        )
        need(response.status_code == 201, f"document {index} -> {response.status_code}")
        created.append(int(response.json()["id"]))
    print(f"PASS ingested {len(created)} documents: {created}")

    #: Field count per contract. ``ContractFieldsResponse`` names the list
    #: ``fields``; reading ``items`` here is how an earlier revision of this smoke
    #: reported zero for a deployment that had extracted everything correctly.
    found: dict[int, int] = {}
    deadline = time.time() + DEADLINE_SECONDS
    while time.time() < deadline and len(found) < len(created):
        for contract_id in created:
            if contract_id in found:
                continue
            fields = requests.get(
                f"{HOST}/api/v1/contracts/{contract_id}/fields", headers=headers, timeout=30
            )
            if fields.status_code != 200:
                continue
            count = len(fields.json().get("fields", []))
            if count:
                found[contract_id] = count
        if len(found) < len(created):
            time.sleep(3)

    missing = sorted(set(created) - set(found))
    need(not missing, f"contracts {missing} were never extracted by the pool")
    print(f"PASS extracted {len(found)} documents from the scaled pool: {found}")

    after = _distribution()
    if before is None or after is None:
        print(
            "SKIP per-replica split: no extractor answered on :9101 inside its "
            "container (this host has no reachable Docker, or the stack is remote). "
            "The extraction assertions above still passed."
        )
        print("SMOKE OK")
        return 0

    # Each replica's own delta, so a replica that idled through this smoke is
    # visibly idle rather than averaged away.
    worked: dict[str, int] = {}
    for container in sorted(after):
        start = before.get(container, {})
        delta = int(after[container].get("extracted", 0.0) - start.get("extracted", 0.0))
        worked[container] = delta
        print(f"  {container}: +{delta} extracted")

    total = sum(worked.values())
    need(
        total == len(created),
        f"the replicas claimed {total} extractions for {len(created)} documents: "
        "either a document was extracted twice, or one was never claimed at all",
    )
    need(
        len(after) == REPLICAS,
        f"{len(after)} of {REPLICAS} replicas answered on :9101",
    )
    active = sum(1 for delta in worked.values() if delta)
    if active < 2:
        print(
            f"NOTE one replica did all the work ({active} of {REPLICAS} active): the "
            "queue is shared, but this run did not exercise the split"
        )
    print(f"PASS {total} documents claimed once each across {active}/{REPLICAS} replicas")
    print("SMOKE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
