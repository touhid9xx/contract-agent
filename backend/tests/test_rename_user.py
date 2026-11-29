"""The ``rename-user`` command.

There is no route that can move an account's login address, and the reason is
structural rather than an oversight: ``PATCH /auth/users/{id}`` accepts only a role
or an active state, and it refuses a caller acting on their *own* row. The person
whose mailbox actually changed is therefore the one person who cannot update it,
which leaves a command run by an operator on the box.

That makes its rules worth pinning, and they are mostly the rules ``create-admin``
already follows:

* **The new address must actually work.** The login test goes through the real ASGI
  app, because an address written to a column that ``POST /auth/login`` cannot
  resolve is a rename that moved an account out of reach — and it would look like a
  success here and nowhere else.
* **The password and the sessions are untouched.** ``token_epoch`` means "the
  credential material changed, end every session"; an address change is not that, so
  a test asserts the epoch did not move rather than leaving it to accident.
* **A taken address is a refusal, not a merge.** ``(tenant_id, email)`` is unique, so
  the alternative is letting the driver raise after the row was already mutated.
* **Every refusal leaves the database byte-identical**, including the audit log: a
  row saying an address moved, written by a run that moved nothing, is a false
  statement in the one table kept as evidence.
* **The audit row carries neither address.** ``AuditLog`` is readable by any
  operator, and the rest of the system encrypts email addresses precisely so they do
  not sit in the clear where a support engineer can read them.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.cli import EXIT_EXISTS, EXIT_FAILED, EXIT_NOT_FOUND, EXIT_OK
from app.cli import main as cli_main
from app.core.config import Settings
from app.db.models import AuditLog, Tenant, User
from app.db.repositories.audit import ACTION_USER_UPDATED, ACTOR_SYSTEM, AUDIT_ENTITY_USER
from app.db.session import session_scope

LOGIN_PATH = "/api/v1/auth/login"

#: Matches ``conftest.DEFAULT_PASSWORD``; protects in-memory databases only.
PASSWORD = "correct-horse-battery-staple"  # nosec B105
OLD_EMAIL = "tushar.barking2@acme.test"
NEW_EMAIL = "tushar.barking25@acme.test"


# --- helpers --------------------------------------------------------------


def audit_rows(session_factory: sessionmaker[Session]) -> list[AuditLog]:
    with session_scope(session_factory) as session:
        return list(session.execute(select(AuditLog)).scalars())


def account(session_factory: sessionmaker[Session], user_id: uuid.UUID) -> User:
    with session_scope(session_factory) as session:
        row = session.get(User, user_id)
        assert row is not None
        session.expunge(row)
        return row


def address_of(session_factory: sessionmaker[Session], user_id: uuid.UUID) -> str:
    return account(session_factory, user_id).email


def login(client: TestClient, email: str, password: str = PASSWORD) -> Response:
    """The real login route: the only proof a written address is reachable."""
    return client.post(LOGIN_PATH, json={"tenant": "acme", "email": email, "password": password})


def argv(*, slug: str = "acme", email: str = OLD_EMAIL, to: str = NEW_EMAIL) -> list[str]:
    """The three arguments, attached with ``=``.

    A value starting with ``-`` then reaches the command's own validator instead of
    being captured by argparse's option parser, which is the same shape
    ``test_create_admin`` uses.
    """
    return [f"--tenant-slug={slug}", f"--email={email}", f"--to={to}"]


@pytest.fixture
def run(session_factory: sessionmaker[Session], settings: Settings) -> Callable[..., int]:
    def _run(*args: str) -> int:
        return cli_main(
            ["rename-user", *args],
            settings=settings,
            session_factory=session_factory,
        )

    return _run


@pytest.fixture
def account_to_rename(make_user: Callable[..., User], tenant: Tenant) -> User:
    return make_user(tenant, email=OLD_EMAIL)


# --- the happy path -------------------------------------------------------


def test_it_moves_the_account_to_the_new_address(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    assert run(*argv()) == EXIT_OK
    assert address_of(session_factory, account_to_rename.id) == NEW_EMAIL


def test_the_new_address_can_log_in_and_the_old_one_cannot(
    run: Callable[..., int], client: TestClient, account_to_rename: User
) -> None:
    """The assertion that makes the command worth having.

    It covers the tenant lookup, the Argon2id verification and the token issue
    together. A rename that wrote the column but left login resolving the old value
    would pass every other test in this file.
    """
    assert run(*argv()) == EXIT_OK

    assert login(client, NEW_EMAIL).status_code == 200, "the new address must work"
    assert login(client, OLD_EMAIL).status_code == 401, "the old address must not"


def test_the_password_is_untouched_so_the_same_one_still_admits(
    run: Callable[..., int], client: TestClient, account_to_rename: User
) -> None:
    assert run(*argv()) == EXIT_OK

    assert login(client, NEW_EMAIL, PASSWORD).status_code == 200
    assert login(client, NEW_EMAIL, "something-else-entirely").status_code == 401


def test_the_sessions_are_not_ended(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    """``token_epoch`` is deliberately left alone.

    The epoch only moves forward, and it is spent when the *credential* changes. An
    address change leaves the password verifying and the role in the token intact, so
    signing everybody out for a bookkeeping edit would be a side effect nobody could
    undo by renaming back. This asserts the decision, so a later "bump it, it is
    probably safer" edit has to argue with a test instead of slipping through.
    """
    before = account(session_factory, account_to_rename.id).token_epoch

    assert run(*argv()) == EXIT_OK

    assert account(session_factory, account_to_rename.id).token_epoch == before


def test_the_account_keeps_its_role_and_active_state(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    assert run(*argv()) == EXIT_OK

    after = account(session_factory, account_to_rename.id)
    assert after.role is account_to_rename.role
    assert after.is_active is True


# --- refusals -------------------------------------------------------------


def test_an_address_held_by_a_colleague_is_refused(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    make_user: Callable[..., User],
    tenant: Tenant,
    account_to_rename: User,
) -> None:
    """Unique ``(tenant_id, email)`` makes the alternative a driver-level raise."""
    colleague = make_user(tenant, email=NEW_EMAIL)
    before = len(audit_rows(session_factory))

    assert run(*argv()) == EXIT_EXISTS

    assert address_of(session_factory, account_to_rename.id) == OLD_EMAIL
    assert address_of(session_factory, colleague.id) == NEW_EMAIL
    assert len(audit_rows(session_factory)) == before, "a refusal must not be logged as a change"


def test_an_unknown_address_is_not_found(
    run: Callable[..., int], session_factory: sessionmaker[Session], tenant: Tenant
) -> None:
    before = len(audit_rows(session_factory))

    assert run(*argv(email="nobody@acme.test")) == EXIT_NOT_FOUND

    assert len(audit_rows(session_factory)) == before


def test_an_unknown_tenant_is_refused(
    run: Callable[..., int], session_factory: sessionmaker[Session], tenant: Tenant
) -> None:
    before = len(audit_rows(session_factory))

    assert run(*argv(slug="no-such-tenant")) == EXIT_FAILED

    assert len(audit_rows(session_factory)) == before


def test_an_inactive_tenant_is_refused(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    tenant: Tenant,
    account_to_rename: User,
) -> None:
    """A deactivated organisation's accounts are unreachable at login anyway.

    Renaming one would look like a fix while leaving the address just as unusable,
    which is worse than the refusal.
    """
    with session_scope(session_factory) as session:
        row = session.get(Tenant, tenant.id)
        assert row is not None
        row.is_active = False

    assert run(*argv()) == EXIT_FAILED
    assert address_of(session_factory, account_to_rename.id) == OLD_EMAIL


def test_a_foreign_tenants_account_cannot_be_reached(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    make_user: Callable[..., User],
    tenant: Tenant,
    other_tenant: Tenant,
) -> None:
    """Scoping comes from the ``--tenant-slug`` argument, never from the address.

    If the lookup were tenant-agnostic, an operator provisioning ``acme`` could move
    an account belonging to ``globex`` by naming an address — which is exactly the
    cross-tenant reach every repository in this codebase exists to prevent.
    """
    outsider = make_user(other_tenant, email=OLD_EMAIL)

    assert run(*argv(slug="acme")) == EXIT_NOT_FOUND
    assert address_of(session_factory, outsider.id) == OLD_EMAIL


def test_the_same_address_in_another_tenant_is_not_a_collision(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    make_user: Callable[..., User],
    tenant: Tenant,
    other_tenant: Tenant,
    account_to_rename: User,
) -> None:
    """Uniqueness is per tenant, so ``globex`` holding the address must not block."""
    make_user(other_tenant, email=NEW_EMAIL)

    assert run(*argv()) == EXIT_OK
    assert address_of(session_factory, account_to_rename.id) == NEW_EMAIL


# --- idempotence ----------------------------------------------------------


def test_renaming_to_the_address_it_already_has_changes_nothing(
    run: Callable[..., int], session_factory: sessionmaker[Session], account_to_rename: User
) -> None:
    """Success, because the caller got what they asked for; silence, because nothing
    happened. ``consent-import`` sets the same precedent for unchanged rows."""
    before = len(audit_rows(session_factory))

    assert run(*argv(to=OLD_EMAIL)) == EXIT_OK

    assert address_of(session_factory, account_to_rename.id) == OLD_EMAIL
    assert len(audit_rows(session_factory)) == before


def test_a_case_only_difference_is_treated_as_unchanged(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    """``normalize_email`` lowercases, so this must not add an audit row claiming a
    change that a reader could not see."""
    before = len(audit_rows(session_factory))

    assert run(*argv(to=OLD_EMAIL.upper())) == EXIT_OK

    assert address_of(session_factory, account_to_rename.id) == OLD_EMAIL
    assert len(audit_rows(session_factory)) == before


def test_the_command_can_be_run_twice(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    """Second run is the no-op branch: the old address no longer exists to find."""
    assert run(*argv()) == EXIT_OK

    assert run(*argv()) == EXIT_NOT_FOUND
    assert address_of(session_factory, account_to_rename.id) == NEW_EMAIL


# --- argument validation --------------------------------------------------


@pytest.mark.parametrize(
    "bad_address",
    ["", "   ", "not-an-address", "@acme.test", "a@", "a b@acme.test", "a" * 300],
)
def test_an_unusable_address_is_refused_whichever_argument_carries_it(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
    bad_address: str,
) -> None:
    """Validation runs before the transaction opens, so neither spelling of the
    mistake can leave a half-moved account behind."""
    before = len(audit_rows(session_factory))

    assert run(*argv(email=bad_address)) == EXIT_FAILED
    assert run(*argv(to=bad_address)) == EXIT_FAILED

    assert address_of(session_factory, account_to_rename.id) == OLD_EMAIL
    assert len(audit_rows(session_factory)) == before


@pytest.mark.parametrize("bad_slug", ["", "   ", "-leading-hyphen", "has space", "a" * 200])
def test_an_unusable_tenant_slug_is_refused(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
    bad_slug: str,
) -> None:
    before = len(audit_rows(session_factory))

    assert run(*argv(slug=bad_slug)) == EXIT_FAILED

    assert address_of(session_factory, account_to_rename.id) == OLD_EMAIL
    assert len(audit_rows(session_factory)) == before


# --- the audit trail ------------------------------------------------------


def test_the_rename_is_audited_as_the_system_actor(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    tenant: Tenant,
    account_to_rename: User,
) -> None:
    assert run(*argv()) == EXIT_OK

    rows = audit_rows(session_factory)
    assert len(rows) == 1
    row = rows[0]
    assert row.action == ACTION_USER_UPDATED
    assert row.entity == AUDIT_ENTITY_USER
    assert row.entity_id == str(account_to_rename.id)
    # A command has no principal behind it. Claiming a human would be a lie a
    # reader could not check, so the actor says what it actually was.
    assert row.actor_type == ACTOR_SYSTEM
    assert row.actor_id is None
    assert row.tenant_id == tenant.id
    assert row.correlation_id


def test_the_audit_row_carries_neither_address(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    """``AuditLog`` is append-only, tenant-readable and never encrypted.

    An email address written here would be a second, permanent, plaintext copy of the
    one field extraction goes to the trouble of sealing — and this table cannot be
    scrubbed when the customer leaves, because nothing in it can be edited.
    """
    assert run(*argv()) == EXIT_OK

    row = audit_rows(session_factory)[0]
    # ``before_state``/``after_state`` are sorted-key JSON text, so searching the raw
    # strings covers exactly what a reader of the table would see.
    written = repr([row.before_state, row.after_state, row.reason])

    assert OLD_EMAIL not in written
    assert NEW_EMAIL not in written
    assert "barking2" not in written
    assert "barking25" not in written


def test_the_audit_row_says_that_the_address_moved(
    run: Callable[..., int],
    session_factory: sessionmaker[Session],
    account_to_rename: User,
) -> None:
    """Silence would be safer but useless: a reader must be able to tell this apart
    from a role change, which is the other thing that writes this action."""
    assert run(*argv()) == EXIT_OK

    row = audit_rows(session_factory)[0]
    assert json.loads(row.before_state or "{}") == {"email_changed": False}
    assert json.loads(row.after_state or "{}") == {"email_changed": True}
    assert "rename-user" in (row.reason or "")
