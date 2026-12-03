"""Database engine creation, SQLite pragma setup, and dialect-aware insert_ignore."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, Table, create_engine, event
from sqlalchemy.dialects.postgresql.dml import OnConflictDoNothing as PgOnConflictDoNothing
from sqlalchemy.dialects.sqlite.dml import OnConflictDoNothing as SqliteOnConflictDoNothing
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.dml import Insert

from shop_scraper.db.models import Base


class InsertIgnore(Insert):
    """INSERT statement that compiles to ON CONFLICT DO NOTHING on SQLite and PostgreSQL."""

    inherit_cache = True


@compiles(InsertIgnore, "sqlite")
def _compile_insert_ignore_sqlite(
    element: InsertIgnore,
    compiler: SQLCompiler,
    **kw: Any,
) -> str:
    clone = element._clone()
    clone._post_values_clause = SqliteOnConflictDoNothing()
    return str(compiler.visit_insert(clone, **kw))  # type: ignore[no-untyped-call]


@compiles(InsertIgnore, "postgresql")
def _compile_insert_ignore_postgresql(
    element: InsertIgnore,
    compiler: SQLCompiler,
    **kw: Any,
) -> str:
    clone = element._clone()
    clone._post_values_clause = PgOnConflictDoNothing()
    return str(compiler.visit_insert(clone, **kw))  # type: ignore[no-untyped-call]


def insert_ignore(model: type[Base] | Table) -> InsertIgnore:
    """Build a dialect-aware INSERT ... ON CONFLICT DO NOTHING statement for model."""
    return InsertIgnore(model)


def _configure_sqlite_connection(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def make_engine(url: str) -> Engine:
    """Create a SQLAlchemy Engine with SQLite pragmas or PostgreSQL pooling."""
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        database = parsed.database
        is_memory = not database or database == ":memory:"
        if not is_memory and database is not None:
            Path(database).expanduser().parent.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "connect_args": {"check_same_thread": False},
            "future": True,
        }
        if is_memory:
            kwargs["poolclass"] = StaticPool
        engine = create_engine(url, **kwargs)
        event.listen(engine, "connect", _configure_sqlite_connection)
        return engine

    return create_engine(url, pool_pre_ping=True, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a configured SQLAlchemy session factory."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(engine: Engine) -> None:
    """Create all tables if they do not yet exist."""
    Base.metadata.create_all(bind=engine)
