import json
import logging
import os
import socket
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from unittest.mock import patch
from uuid import uuid4

import dotenv
import psycopg
import pytest
from sqlalchemy import create_engine, event, make_url, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema


_connect_test_postgres = psycopg.connect


def _deny_connection(*args, **kwargs):
    raise AssertionError("External connections are disabled outside the isolated PostgreSQL fixture")


def pytest_configure(config):
    guards = ExitStack()
    config.add_cleanup(guards.close)
    guards.enter_context(patch.object(dotenv, "load_dotenv", return_value=False))
    guards.enter_context(patch.object(psycopg, "connect", _deny_connection))
    guards.enter_context(patch.object(socket.socket, "connect", _deny_connection))
    guards.enter_context(patch.object(socket.socket, "connect_ex", _deny_connection))
    guards.enter_context(patch.object(socket, "getaddrinfo", _deny_connection))

    # Construct the production engine with dummy parameters before test imports.
    with patch.dict(os.environ, {
        "DB_HOST": "127.0.0.1",
        "DB_PORT": "5432",
        "DB_NAME": "blocked",
        "DB_USER": "blocked",
        "DB_PASSWORD": "",
    }), patch.object(logging, "FileHandler", return_value=logging.NullHandler()):
        from game_data_platform.database import engine

    for event_name in ("do_connect", "checkout"):
        event.listen(engine, event_name, _deny_connection)
        guards.callback(event.remove, engine, event_name, _deny_connection)


def _test_database_url():
    dsn = os.getenv("GDP_TEST_DATABASE_URL")
    if os.getenv("GDP_TEST_ALLOW_DB") != "1" or not dsn:
        pytest.skip("Requires GDP_TEST_ALLOW_DB=1 and GDP_TEST_DATABASE_URL")

    try:
        url = make_url(dsn)
    except (ArgumentError, ValueError):
        pytest.fail("Invalid test PostgreSQL URL", pytrace=False)

    if (
        url.drivername != "postgresql+psycopg"
        or url.host not in {"127.0.0.1", "::1"}
        or not url.port
        or url.username != "gdp_test"
        or not url.password
        or not url.database
        or not url.database.startswith("gdp_test_")
        or url.query
    ):
        pytest.fail(
            "Use an explicit loopback port, gdp_test role, password and gdp_test_* DB",
            pytrace=False,
        )
    return url


@dataclass(frozen=True)
class IsolatedPostgres:
    engine: Engine
    sessions: sessionmaker
    connect: Callable[[], psycopg.Connection]


@pytest.fixture
def isolated_postgres():
    """Provision one disposable schema with independent connections per test."""
    from game_data_platform.models import Base

    url = _test_database_url()
    schema = f"gdp_test_{uuid4().hex}"

    def connect():
        return _connect_test_postgres(
            host=url.host,
            hostaddr=url.host,
            port=url.port,
            user=url.username,
            password=url.password,
            dbname=url.database,
            connect_timeout=5,
            sslmode="disable",
            gssencmode="disable",
            passfile="/dev/null",
            options=f"-csearch_path={schema} -cstatement_timeout=10000",
        )

    engine = create_engine("postgresql+psycopg://", creator=connect, poolclass=NullPool)
    try:
        with engine.begin() as connection:
            database, role, can_admin, version = connection.execute(text("""
                SELECT current_database(), current_user,
                       rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls,
                       current_setting('server_version_num')::integer
                FROM pg_roles
                WHERE rolname = current_user
            """)).one()
            if database != url.database or role != url.username or can_admin or version // 10000 != 17:
                pytest.fail("Requires PostgreSQL 17 and the dedicated unprivileged test role")
            connection.execute(CreateSchema(schema))
            Base.metadata.create_all(connection)

        try:
            yield IsolatedPostgres(engine, sessionmaker(bind=engine), connect)
        finally:
            with engine.begin() as connection:
                Base.metadata.drop_all(connection)
                connection.execute(DropSchema(schema))
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def no_compose_database(monkeypatch):
    """The socket guards do not cover `docker compose exec`; stop it here."""
    from game_data_platform import compose_db

    def stopped(script, timeout=10):
        raise compose_db.DatabaseUnavailable("Compose database is disabled in tests")

    monkeypatch.setattr(compose_db, "run_script", stopped)


@pytest.fixture
def compose_database(isolated_postgres, monkeypatch, no_compose_database):
    """Run the host tools' exact psql scripts in the disposable schema instead."""
    from game_data_platform import compose_db

    def run_script(script, timeout=10):
        output = []
        try:
            with isolated_postgres.connect() as connection:
                connection.autocommit = True
                cursor = connection.execute(script)
                while True:
                    if cursor.description:
                        output += [json.dumps(row[0]) for row in cursor.fetchall()]
                    if not cursor.nextset():
                        break
        except psycopg.Error as exc:
            raise compose_db.DatabaseUnavailable(type(exc).__name__) from exc
        return "\n".join(output)

    monkeypatch.setattr(compose_db, "run_script", run_script)
    return isolated_postgres
