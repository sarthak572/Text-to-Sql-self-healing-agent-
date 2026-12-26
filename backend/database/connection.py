"""Read-only database access for the app.

Every query the app runs goes through this module, so the safety limits
(read-only transaction, timeout, row limit) live in one place.
"""

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from dotenv import load_dotenv
from sqlalchemy import Engine, create_engine, text

load_dotenv()

STATEMENT_TIMEOUT_MS = 5_000
ROW_LIMIT = 1_000


@dataclass
class QueryResult:
    """Rows returned by a query, with their column names.

    `truncated` is True when the query had more than ROW_LIMIT rows
    and only the first ROW_LIMIT were kept.
    """

    columns: list[str]
    rows: list[tuple[Any, ...]]
    truncated: bool = False


def get_database_url() -> str:
    """Return the read-only connection string from the environment."""
    url = os.getenv("DATABASE_URL")
    if not url:
        # Never include the URL itself in errors: it contains the password.
        raise RuntimeError(
            "DATABASE_URL is not set. Copy .env.example to .env and fill it in."
        )
    return url


def create_readonly_engine(url: str | None = None) -> Engine:
    """Create an engine with a small connection pool.

    `url` lets tests point at a different database; the app leaves it empty.
    """
    return create_engine(
        url or get_database_url(),
        pool_size=5,          # connections kept open and reused
        max_overflow=5,       # extra connections allowed during a burst
        pool_pre_ping=True,   # check a connection still works before lending it
        pool_recycle=1800,    # replace connections older than 30 minutes
    )


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    """Return the app's shared engine, creating it on first use."""
    return create_readonly_engine()


def run_query(sql: str, engine: Engine | None = None) -> QueryResult:
    """Run one query inside a read-only transaction with a timeout.

    The transaction is always rolled back, so nothing is ever saved.
    `engine` lets tests pass their own; the app leaves it empty.
    """
    engine = engine or get_engine()
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            # Must be the first statement in the transaction.
            conn.execute(text("SET TRANSACTION READ ONLY"))
            # LOCAL: the timeout ends with this transaction, so it never
            # leaks onto the next query that reuses this pooled connection.
            conn.execute(text(f"SET LOCAL statement_timeout = {STATEMENT_TIMEOUT_MS}"))

            # stream_results uses a server-side cursor: rows stay in Postgres
            # until fetched, so a huge result never fills our memory.
            result = conn.execute(
                text(sql), execution_options={"stream_results": True}
            )
            if not result.returns_rows:
                return QueryResult(columns=[], rows=[])

            columns = list(result.keys())
            # One extra row tells us whether the result was cut off.
            fetched = result.fetchmany(ROW_LIMIT + 1)
            result.close()

            truncated = len(fetched) > ROW_LIMIT
            rows = [tuple(row) for row in fetched[:ROW_LIMIT]]
            return QueryResult(columns=columns, rows=rows, truncated=truncated)
        finally:
            tx.rollback()
