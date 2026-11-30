"""Direct PostgreSQL access for Wiki tests that set up or inspect raw state."""

from typing import Any


def rows(database: Any, query: str, params: tuple[object, ...] = ()) -> list[tuple]:  # type: ignore[type-arg]
    with database.connection() as conn:
        return [tuple(row.values()) for row in conn.execute(query, params).fetchall()]


def run(database: Any, query: str, params: tuple[object, ...] = ()) -> None:
    with database.connection() as conn:
        conn.execute(query, params)
