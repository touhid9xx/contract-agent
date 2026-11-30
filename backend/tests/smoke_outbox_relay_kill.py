"""P2-L: the outbox relay killed mid-batch, and what survives it.

Why this file exists
--------------------
The relay's own docstring states the delivery contract: a publish is recorded in
its **own** transaction, so a crash between "delivered to the transport" and
"marked published" re-publishes on reclaim. That is at-least-once, and consumers
de-duplicate on ``event_id``. Until now that sentence rested on unit tests that
call ``claim_due`` twice in one process and on a ``StubPublisher`` — which cannot
crash, and therefore cannot exercise the window the sentence is about.

This script is that window, opened. It runs the real :class:`OutboxRelay` in a
real child process, lets it publish part of a claimed batch, and then kills that
process the way a crash kills one: no ``finally``, no ``atexit``, no flush, no
clean ``engine.dispose()``. The rows it had claimed stay ``publishing`` with a
live lease. The journey then measures three things the unit tests cannot:

1. **Nothing is lost.** Every event enqueued is delivered by the time the
   journey ends, including the one that was in flight when the process died.
2. **The duplicate is real and bounded.** Reclaiming a row whose publish
   succeeded but whose outcome was never recorded re-publishes it. By
   construction that is exactly one duplicate, not zero and not N.
3. **De-duplicating on ``event_id`` makes the effect exactly-once.** The journal
   the child writes is the consumer's view; grouping it by ``event_id`` yields
   exactly the enqueued set.

It also proves the lease is what makes this safe rather than lucky: a reclaim
attempted *before* the crashed batch's lease expires claims nothing, and a
stale owner that comes back afterwards is told by ``record_outcome`` that it no
longer owns the row, so it cannot overwrite the new owner's verdict.

What it does not prove
----------------------
It runs on SQLite, so ``FOR UPDATE SKIP LOCKED`` is omitted by SQLAlchemy and
``claim_due``'s concurrency guarantee is not exercised here — that is the MySQL
integration test's job (``test_outbox_relay.py`` says the same). What this
journey adds is orthogonal to locking: it is about a **process that stops
existing** between two transactions. It also says nothing about a broker that
accepts a message and then drops it, which no counter in this repository
observes, and it does not run in CI — no CI job boots a relay or gives it two
seconds of wall clock to die in. Every figure quoted from it comes from running
it by hand.

How to run it
-------------
From the repository root::

    venv\\Scripts\\python.exe backend/tests/smoke_outbox_relay_kill.py

Exit code 0 means every step passed. Non-zero means a step failed, and the
failing step is named with the child's stdout/stderr so the reason is visible
rather than inferred. Nothing is left behind: the database and the journal live
in a temporary directory removed at exit.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

# The bootstrap mirrors the other smoke journeys: the backend is not an installed
# distribution, and APP_ENV must be pinned before app.core.config is imported so
# production validation cannot fire.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BACKEND_DIR))
os.environ.setdefault("APP_ENV", "test")

from sqlalchemy import Engine, create_engine, event, select, update  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app.db.base import Base, utc_now  # noqa: E402
from app.db.models import OutboxEvent, Tenant  # noqa: E402
from app.db.repositories.outbox import OutboxRepository, enqueue_event  # noqa: E402
from app.db.session import session_scope  # noqa: E402
from app.workers.outbox_relay import OutboxRelay  # noqa: E402

# ``need``/``say`` are imported rather than copied, so a fourth version of the
# same two functions cannot drift from the ones the other journeys use.
from tests.smoke_worker_metrics import SmokeError, need, say  # noqa: E402

#: Events enqueued. Large enough that the crash lands in the middle of a claimed
#: batch rather than at its end, small enough that the journal is readable by eye
#: when a step fails.
EVENT_COUNT = 24

#: Publishes the doomed process completes before it kills itself. Deliberately
#: neither 1 nor ``EVENT_COUNT``: the interesting state is a batch that is
#: *partly* published, with the rest claimed and leased but never sent.
KILL_AFTER = 7

#: A short lease, so waiting for expiry costs seconds instead of the 120 s default.
#: ``outbox_lease_seconds`` is bounded ``gt=0, le=3600``, so 2 is legal.
LEASE_SECONDS = 2

#: Added to the lease before the reclaim is attempted. Measured on a wall clock
#: against a value written by another process, so it must be a margin, not zero.
LEASE_MARGIN_SECONDS = 1.5

#: Well above the two attempts a row in this journey can accumulate, so no row is
#: parked by the ``max_attempts`` path and the counts stay about the crash.
MAX_ATTEMPTS = 10

#: Irrelevant here (the child calls ``run_once`` once), but the constructor needs
#: one. Small, so a future edit that waits on it does not stall the journey.
POLL_INTERVAL_SECONDS = 0.1

#: The topic the seeded events carry. Any string: the journal is the transport.
TOPIC = "contracts.v1"

#: What a hard-killed child reports. ``-SIGKILL`` on POSIX; ``os._exit(137)`` is
#: the Windows path, which terminates the process without running any handler.
CRASH_EXIT_CODES = {-9, 137}

#: Bounded so a hung child fails the journey in seconds rather than hanging it.
CHILD_TIMEOUT_SECONDS = 120


# --- process bootstrap ----------------------------------------------------
def _hard_exit() -> None:
    """Stop this process the way a crash does: no cleanup of any kind runs."""
    # ``getattr`` rather than attribute access: ``signal.SIGKILL`` does not exist
    # on Windows, and a type checker reading this file on Windows is right to say
    # so. On POSIX the name is there and this is a real SIGKILL.
    sigkill = getattr(signal, "SIGKILL", None)
    if sigkill is not None:
        os.kill(os.getpid(), sigkill)
    # Windows has no SIGKILL; ``os._exit`` is the closest honest equivalent —
    # it skips ``finally``, ``atexit`` and buffered flushes exactly as SIGKILL
    # does on POSIX. Both leave a claimed row leased in the database.
    os._exit(137)


def _engine_for(path: Path) -> Engine:
    """An engine on this journey's database file, with SQLite's FKs switched on."""
    engine = create_engine(f"sqlite:///{path.as_posix()}")

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection: object, _record: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


class JournalPublisher:
    """A transport whose broker is a JSON-lines file, and which can die mid-send.

    Using a file rather than a stub keeps the published fact durable *outside*
    the process that produced it: after the child is gone, the journal is the
    only record of what the transport saw, which is precisely what a consumer's
    de-duplication would be reading.
    """

    def __init__(self, journal: Path, *, worker_id: str, die_after: int = 0) -> None:
        self._journal = journal
        self._worker_id = worker_id
        self._die_after = die_after
        self._sends = 0

    def publish(self, event: OutboxEvent) -> None:
        self._sends += 1
        self._append(str(event.event_id))
        if self._die_after and self._sends >= self._die_after:
            # The send already happened and is on disk; the crash lands between
            # it and ``record_outcome``, which is the window this drill is about.
            _hard_exit()

    def _append(self, event_id: str) -> None:
        line = json.dumps({"event_id": event_id, "worker": self._worker_id})
        with self._journal.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            # fsync before returning: a duplicate that was never flushed would
            # make the journey under-report the at-least-once window.
            os.fsync(handle.fileno())


def _child(argv: list[str]) -> int:
    """The relay, run as its own process so it can be killed as one."""
    database = Path(_arg(argv, "--database"))
    journal = Path(_arg(argv, "--journal"))
    worker_id = _arg(argv, "--worker-id")
    die_after = int(_arg(argv, "--die-after"))

    engine = _engine_for(database)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    relay = OutboxRelay(
        factory,
        JournalPublisher(journal, worker_id=worker_id, die_after=die_after),
        batch_size=EVENT_COUNT,
        lease_seconds=LEASE_SECONDS,
        max_attempts=MAX_ATTEMPTS,
        poll_interval_seconds=POLL_INTERVAL_SECONDS,
        worker_id=worker_id,
    )
    try:
        published = relay.run_once()
    finally:
        engine.dispose()
    print(json.dumps({"worker": worker_id, "published": published}), flush=True)
    return 0


def _arg(argv: list[str], name: str) -> str:
    """Read ``--name value`` from an argv slice without argparse's fanfare."""
    if name not in argv:
        raise SmokeError(f"{name} is missing from the child arguments: {argv}")
    return argv[argv.index(name) + 1]


# --- database helpers -----------------------------------------------------
def build_database(path: Path) -> tuple[Engine, sessionmaker[Session], list[str]]:
    """Create the schema and ``EVENT_COUNT`` events in one transaction.

    They are enqueued in a single transaction on purpose: that is how the outbox
    is meant to be used, and it means the relay sees one claimed batch rather
    than a trickle it can finish before the crash.
    """
    engine = _engine_for(path)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    with factory() as session:
        tenant = Tenant(name="Smoke Relay Ltd", slug="smoke-outbox-relay-kill")
        session.add(tenant)
        session.flush()
        enqueued: list[str] = []
        for n in range(EVENT_COUNT):
            row = enqueue_event(
                session,
                tenant_id=tenant.id,
                correlation_id=f"smoke-relay-kill-{n:03d}",
                event_type="contract.ingested",
                topic=TOPIC,
                partition_key="smoke-relay-kill",
                payload={"n": n},
            )
            enqueued.append(str(row.event_id))
        session.commit()

    engine.dispose()
    return engine, factory, enqueued


def rows_by_event(factory: sessionmaker[Session]) -> dict[str, tuple[int, str, int, str | None]]:
    """Every outbox row, keyed by ``event_id``: ``(id, status, attempts, owner)``."""
    with factory() as session:
        found = session.execute(select(OutboxEvent).order_by(OutboxEvent.id)).scalars().all()
        return {
            str(row.event_id): (row.id, str(row.status), row.attempts, row.locked_by)
            for row in found
        }


def journal_ids(path: Path) -> list[str]:
    """What the transport was handed, in order, one event id per line."""
    if not path.exists():
        return []
    return [
        str(json.loads(line)["event_id"])
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


@contextmanager
def repository(factory: sessionmaker[Session], worker_id: str) -> Iterator[OutboxRepository]:
    """A repository on its own committed transaction, as the relay builds one."""
    with session_scope(factory) as session:
        yield OutboxRepository(
            session,
            worker_id=worker_id,
            lease_seconds=LEASE_SECONDS,
            max_attempts=MAX_ATTEMPTS,
        )


# --- the journey ----------------------------------------------------------
def run_child(
    database: Path, journal: Path, *, worker_id: str, die_after: int
) -> subprocess.CompletedProcess[str]:
    """Run the child relay; ``die_after=0`` means it runs to completion."""
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--child",
        "--database",
        str(database),
        "--journal",
        str(journal),
        "--worker-id",
        worker_id,
        "--die-after",
        str(die_after),
    ]
    return subprocess.run(  # noqa: S603 - argv is this module's own table, never a shell string
        command, capture_output=True, text=True, timeout=CHILD_TIMEOUT_SECONDS
    )


def crash_phase(database: Path, journal: Path, factory: sessionmaker[Session]) -> str:
    """Kill a relay mid-batch and return the event it died holding."""
    crashed = run_child(database, journal, worker_id="relay-a", die_after=KILL_AFTER)
    need(
        crashed.returncode in CRASH_EXIT_CODES,
        f"relay A was expected to die abruptly, exit {crashed.returncode}: "
        f"stdout={crashed.stdout!r} stderr={crashed.stderr[-800:]!r}",
    )
    say("relay A was killed mid-batch", f"after {KILL_AFTER} publishes, exit {crashed.returncode}")

    sent = journal_ids(journal)
    need(
        len(sent) == KILL_AFTER,
        f"the transport saw {len(sent)} events, expected the {KILL_AFTER} sent before the crash",
    )

    rows = rows_by_event(factory)
    need(len(rows) == EVENT_COUNT, f"{len(rows)} rows exist, expected {EVENT_COUNT}")

    published = {event for event, (_, status, _, _) in rows.items() if status == "published"}
    leased = {event for event, (_, status, _, _) in rows.items() if status == "publishing"}

    # The crash window, made visible: everything the process finished recording
    # is shorter by exactly one than everything the transport received.
    need(
        published == set(sent[:-1]),
        f"recorded {len(published)} publishes but the transport saw {len(sent)}: "
        "the last send should be the only one not yet recorded",
    )
    need(
        sent[-1] in leased,
        "the event in flight when the process died is not leased — there is no crash window to measure",
    )
    need(
        len(leased) == EVENT_COUNT - len(published),
        f"{len(leased)} rows are leased, expected the {EVENT_COUNT - len(published)} unrecorded",
    )

    owners = {owner for _, status, _, owner in rows.values() if status == "publishing"}
    need(owners == {"relay-a"}, f"the leased rows are owned by {owners}, expected only relay-a")

    say(
        "one publish is unrecorded and the rest of the batch is leased",
        f"{len(published)} published, {len(leased)} leased to the dead worker",
    )
    return sent[-1]


def lease_phase(factory: sessionmaker[Session]) -> None:
    """A reclaim before the lease expires must claim nothing."""
    with repository(factory, "relay-b") as repo:
        early = repo.claim_due(EVENT_COUNT)
    need(
        not early,
        f"a reclaim before the lease expired claimed {len(early)} rows: "
        "the lease is not holding the crashed batch",
    )
    say("a reclaim while the lease is live claims nothing", "the crashed batch stays owned")


def recovery_phase(
    database: Path,
    journal: Path,
    factory: sessionmaker[Session],
    enqueued: list[str],
    crashed_event: str,
) -> None:
    """Wait for expiry, restart, and measure what the restart delivered."""
    say(
        "waiting for the lease to expire",
        f"{LEASE_SECONDS + LEASE_MARGIN_SECONDS:.1f}s",
    )
    time.sleep(LEASE_SECONDS + LEASE_MARGIN_SECONDS)

    recovered = run_child(database, journal, worker_id="relay-b", die_after=0)
    need(
        recovered.returncode == 0,
        f"relay B failed, exit {recovered.returncode}: stderr={recovered.stderr[-800:]!r}",
    )

    delivered = journal_ids(journal)
    counts = Counter(delivered)

    # 1. No loss. The set the transport saw equals the set that was enqueued.
    need(
        set(counts) == set(enqueued),
        f"{len(set(enqueued) - set(counts))} events were never delivered and "
        f"{len(set(counts) - set(enqueued))} appeared from nowhere",
    )

    # 2. The duplicate is real and bounded: exactly one, and it is the event
    #    whose publish the crashed process never got to record.
    duplicated = sorted(event for event, times in counts.items() if times > 1)
    need(
        duplicated == [crashed_event],
        f"expected the in-flight event to be the only duplicate, saw {duplicated}",
    )
    need(
        len(delivered) == EVENT_COUNT + 1,
        f"{len(delivered)} publishes for {EVENT_COUNT} events, expected exactly one duplicate",
    )

    # 3. Exactly-once *effect*: the consumer's de-duplication is the guarantee,
    #    and it lands on the enqueued set with no help from the broker.
    need(
        len(set(delivered)) == EVENT_COUNT,
        f"de-duplicating the journal yields {len(set(delivered))} effects, expected {EVENT_COUNT}",
    )

    rows = rows_by_event(factory)
    not_published = {event for event, (_, status, _, _) in rows.items() if status != "published"}
    need(not not_published, f"{len(not_published)} rows are still not published after recovery")
    owners = {owner for _, _, _, owner in rows.values()}
    need(owners == {None}, f"a settled row still holds a lease: {owners}")

    attempts = {event: row[2] for event, row in rows.items()}
    need(
        attempts[crashed_event] == 2,
        f"the in-flight event was attempted {attempts[crashed_event]} times, expected 2",
    )
    need(
        attempts[enqueued[0]] == 1,
        f"an event published before the crash was attempted {attempts[enqueued[0]]} times, expected 1",
    )

    say(
        "every event delivered, one duplicate, de-duplicated to the enqueued set",
        f"{len(delivered)} publishes, {len(set(delivered))} effects, {len(set(enqueued))} enqueued",
    )


def fencing_phase(factory: sessionmaker[Session]) -> None:
    """A stale owner must be refused the row another worker has taken over.

    Deterministic and clock-free: the lease is expired by writing ``locked_until``
    into the past, which is exactly what ``claim_due`` reads it as after the wait
    it cannot be asked to perform.
    """
    with factory() as session:
        tenant = session.execute(select(Tenant).order_by(Tenant.id)).scalars().first()
        # A plain check, not ``need``: ``need`` returns ``None``, so it cannot
        # narrow the type and the next line would be an optional-member error.
        if tenant is None:
            raise SmokeError("the seeded tenant is missing")
        row = enqueue_event(
            session,
            tenant_id=tenant.id,
            correlation_id="smoke-relay-kill-fence",
            event_type="contract.ingested",
            topic=TOPIC,
            partition_key="smoke-relay-kill",
            payload={"n": "fence"},
        )
        session.commit()
        row_id, event_id = row.id, str(row.event_id)

    with repository(factory, "relay-a") as repo:
        claimed = repo.claim_due(EVENT_COUNT)
    need(
        [str(event.event_id) for event in claimed] == [event_id],
        "the fencing step expected to claim exactly the event it just enqueued",
    )

    with session_scope(factory) as session:
        session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == row_id)
            .values(locked_until=utc_now() - timedelta(seconds=1))
        )

    with repository(factory, "relay-b") as repo:
        taken = repo.claim_due(EVENT_COUNT)
    need(
        [str(event.event_id) for event in taken] == [event_id],
        "the second worker did not take over an expired lease",
    )

    with repository(factory, "relay-a") as repo:
        stale = repo.record_outcome(row_id, error=None)
    need(
        stale is None,
        "the stale owner recorded an outcome on a row it no longer held: the fence failed",
    )

    with repository(factory, "relay-b") as repo:
        fresh = repo.record_outcome(row_id, error=None)
    need(fresh is not None, "the current owner could not record its own publish")

    final = rows_by_event(factory)[event_id]
    need(final[1] == "published", f"the fenced row ended {final[1]}, expected published")
    need(final[2] == 2, f"the fenced row took {final[2]} attempts, expected 2")

    say(
        "the stale owner was refused and the new owner's verdict stands",
        "record_outcome returned None rather than overwriting",
    )


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if "--child" in arguments:
        return _child(arguments[arguments.index("--child") + 1 :])

    try:
        with tempfile.TemporaryDirectory(prefix="p2l-relay-kill-") as workdir:
            root = Path(workdir)
            database = root / "outbox.sqlite3"
            journal = root / "publishes.jsonl"

            engine, factory, enqueued = build_database(database)
            say("seeded the outbox", f"{len(enqueued)} events in one transaction")

            crashed_event = crash_phase(database, journal, factory)
            lease_phase(factory)
            recovery_phase(database, journal, factory, enqueued, crashed_event)
            fencing_phase(factory)

            # Windows keeps the database file handle open while a pooled
            # connection lives, so the temporary directory cannot be removed
            # until the pool is closed. Disposing here is why this script exits
            # cleanly instead of dying in TemporaryDirectory.cleanup.
            engine.dispose()

        print("\nP2-L holds: a killed relay loses no event.", flush=True)
        return 0
    except SmokeError as failure:
        print(f"\nfailed: {failure}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
