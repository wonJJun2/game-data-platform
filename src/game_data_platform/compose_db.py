"""Run SQL in this project's Compose database, the one the Discord bot uses.

On this PC ``localhost:5432`` can be answered by an unrelated PostgreSQL inside
WSL that has the same database and role names. Host-side tools therefore go
through ``docker compose exec db`` instead of the DB_HOST/DB_PORT settings.
"""
from decimal import Decimal
import json
import logging
from pathlib import Path
import subprocess

from sqlalchemy.dialects import postgresql

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
PSQL = [
    "docker", "compose", "exec", "-T", "db", "sh", "-c",
    'exec psql -XAtq -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
]


class DatabaseUnavailable(Exception):
    """The script did not complete. For a write, the outcome must be re-read."""


def run_script(script: str, timeout: float = 10) -> str:
    """Success means psql reached the end of the script, including its COMMIT."""
    try:
        return subprocess.run(
            PSQL, input=script, capture_output=True, text=True, encoding="utf-8",
            check=True, timeout=timeout, cwd=PROJECT_ROOT,
        ).stdout
    except subprocess.CalledProcessError as exc:
        logger.warning("Compose database: %s", (exc.stderr or "").strip()[-500:])
        raise DatabaseUnavailable("Project database rejected the request or is stopped") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Compose database: %s", type(exc).__name__)
        raise DatabaseUnavailable("Project database is not reachable") from exc


def _parse(output: str):
    try:
        return json.loads(output, parse_float=Decimal)
    except ValueError as exc:
        raise DatabaseUnavailable("Unexpected database output") from exc


def read(**queries: str) -> dict[str, list[dict]]:
    """Run trusted SELECTs against one read-only snapshot, returned by name."""
    columns = ", ".join(
        f"'{name}', (SELECT coalesce(json_agg(q), '[]') FROM ({sql}) q)"
        for name, sql in queries.items()
    )
    return _parse(run_script(
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        "SET LOCAL statement_timeout = '4s';\n"
        f"SELECT json_build_object({columns});\nCOMMIT;\n"
    ))


def write(statement) -> list[int]:
    """Commit one INSERT/UPDATE/DELETE ... RETURNING id and return the ids.

    Server-side limits are shorter than the client timeout, so a request that
    the client gave up on cannot still be waiting to commit afterwards.
    """
    sql = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True},
    )
    return _parse(run_script(
        "BEGIN;\nSET LOCAL statement_timeout = '4s';\nSET LOCAL lock_timeout = '3s';\n"
        f"WITH changed AS ({sql}) SELECT coalesce(json_agg(id), '[]') FROM changed;\nCOMMIT;\n"
    ))
