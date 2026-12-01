"""Opt-in policy for backend transport/lifecycle unit tests.

These tests exercise accounting, cancellation and protocol handling. They ask
for ``transport_policy`` explicitly (usually through ``pytestmark``). It is a
real ``LlmPolicy`` over an allow-all resolver, never a Mock, so the shipped
prepare/check path still runs. Fail-closed defaults and real resolvers are
covered in test_llm_policy.py.
"""

import pytest

from weaver.db import database as _database
from weaver.llm import policy

# A Unit of Work opened inside another one on the same thread (a store built
# from the Database writing while a UoW is open) fails at once in tests: with a
# small pool it deadlocks under load (see weaver.db.database).
_database.NESTED_UOW_POLICY = "raise"
_database.NESTED_READ_POLICY = "raise"


class _AnyOrigin:
    def resolve(self, source_id: str) -> tuple[str, str | None]:
        return ("call", None)


class _TransportPolicy(policy.LlmPolicy):
    """Supplies the caller lineage that these tests deliberately omit."""

    def prepare(self, system: str, user: str) -> policy.PreparedInput:
        with policy.provenance_scope(["fixture"]):
            return super().prepare(system, user)


@pytest.fixture
def transport_policy(monkeypatch):
    stand_in = _TransportPolicy(
        _AnyOrigin(), shared_sources=lambda: (), webex_present=lambda: False
    )
    monkeypatch.setattr(policy, "default_policy", lambda: stand_in)
    # The factory imports the same function for constructing configured clients.
    monkeypatch.setattr("weaver.llm.default_policy", lambda: stand_in)
    return stand_in


# --- PostgreSQL (ADR-054) -------------------------------------------------
# One temporary cluster per session (or WEAVER_TEST_DATABASE_URL), a migrated
# template, and a fresh database per test. Started only by tests that ask.


@pytest.fixture(scope="session")
def postgres_server():
    """Server on which tests create databases; fails loudly when absent."""
    from server.tests.harness.postgres import PostgresUnavailable, start_server

    try:
        server = start_server()
    except PostgresUnavailable as error:
        pytest.fail(str(error), pytrace=False)
    yield server
    server.close()


@pytest.fixture(scope="session")
def postgres_template(postgres_server):
    """Name of a database with every migration applied, used as a template."""
    from server.tests.harness.postgres import unique_name

    from weaver.db.migrate import migrate

    name = unique_name("weaver_template")
    migrate(postgres_server.create_database(name))
    yield name
    postgres_server.drop_database(name)


@pytest.fixture
def database_url(postgres_server, postgres_template):
    """URL of a fresh, fully migrated database dropped after the test."""
    from server.tests.harness.postgres import unique_name

    name = unique_name("weaver_test")
    yield postgres_server.create_database(name, template=postgres_template)
    postgres_server.drop_database(name)


@pytest.fixture
def empty_database_url(postgres_server):
    """URL of a fresh database without any migration applied."""
    from server.tests.harness.postgres import unique_name

    name = unique_name("weaver_empty")
    yield postgres_server.create_database(name)
    postgres_server.drop_database(name)


@pytest.fixture
def db_clock():
    """Manual clock injected into Database, queue, scheduler and trackers."""
    from server.tests.harness.postgres import ManualClock

    return ManualClock()


@pytest.fixture
def database(database_url, db_clock):
    """Pooled ``Database`` over ``database_url`` using ``db_clock``."""
    from weaver.db.database import Database

    with Database(database_url, clock=db_clock) as db:
        yield db


@pytest.fixture
def databases(postgres_server, postgres_template, db_clock):
    """``databases(state_root)``: one fresh database per simulated server."""
    from server.tests.harness.postgres import Databases

    opened = Databases(postgres_server, postgres_template, db_clock)
    yield opened
    opened.close()
