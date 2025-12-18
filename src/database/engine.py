from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable, Mapping, Sequence
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .settings import DatabaseSettings

# SQLAlchemy imports (optional)
try:
    from sqlalchemy.ext.asyncio import AsyncEngine as SQLAlchemyAsyncEngine
    from sqlalchemy.ext.asyncio import AsyncSession as SQLAlchemyAsyncSession
    from sqlalchemy.ext.asyncio import create_async_engine as sqlalchemy_create_async_engine
    from sqlalchemy import text
    SQLALCHEMY_AVAILABLE = True
except ImportError:
    SQLALCHEMY_AVAILABLE = False


@dataclass(slots=True)
class AsyncCursorResult:
    """Wrapper around sqlite3 cursor for async workflows."""

    _cursor: sqlite3.Cursor

    def fetchall(self) -> list[sqlite3.Row]:
        return self._cursor.fetchall()

    def fetchone(self) -> sqlite3.Row | None:
        return self._cursor.fetchone()

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    @property
    def lastrowid(self) -> int | None:
        return self._cursor.lastrowid


class AsyncSession:
    def __init__(self, engine: "AsyncEngine") -> None:
        self._engine = engine
        self._connection = engine.connection
        self._lock = engine._lock

    async def __aenter__(self) -> "AsyncSession":
        await self._lock.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            await asyncio.to_thread(self._connection.commit)
        else:
            await asyncio.to_thread(self._connection.rollback)
        self._lock.release()

    async def execute(self, sql: str, parameters: tuple | list | None = None) -> AsyncCursorResult:
        params = parameters or ()
        cursor = await asyncio.to_thread(self._connection.execute, sql, params)
        return AsyncCursorResult(cursor)

    async def commit(self) -> None:
        await asyncio.to_thread(self._connection.commit)

    async def rollback(self) -> None:
        await asyncio.to_thread(self._connection.rollback)


class AsyncEngine:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def begin(self) -> AsyncSession:
        session = AsyncSession(self)
        try:
            await session.__aenter__()
            yield session
            await session.__aexit__(None, None, None)
        except Exception as exc:  # noqa: BLE001
            await session.__aexit__(type(exc), exc, exc.__traceback__)
            raise

    def session_factory(self) -> Callable[[], AsyncSession]:
        return lambda: AsyncSession(self)

    async def dispose(self) -> None:
        await asyncio.to_thread(self.connection.close)


# SQLAlchemy wrapper classes for unified interface
if SQLALCHEMY_AVAILABLE:
    def _prepare_sqlalchemy_statement(
        sql: str, parameters: Sequence | None
    ) -> tuple[str, Mapping[str, object]]:
        """Convert positional placeholders into SQLAlchemy named parameters."""

        if parameters is None:
            return sql, {}

        bound_params: dict[str, object] = {}
        parts: list[str] = []
        param_index = 0

        i = 0
        n = len(sql)
        while i < n:
            ch = sql[i]
            if ch == "?":
                key = f"param_{param_index}"
                parts.append(f":{key}")
                try:
                    bound_params[key] = parameters[param_index]
                except IndexError as exc:  # pragma: no cover - defensive
                    raise ValueError("parameter count does not match placeholders") from exc
                param_index += 1
                i += 1
                continue
            if ch == "%" and i + 1 < n and sql[i + 1] == "s":
                key = f"param_{param_index}"
                parts.append(f":{key}")
                try:
                    bound_params[key] = parameters[param_index]
                except IndexError as exc:  # pragma: no cover - defensive
                    raise ValueError("parameter count does not match placeholders") from exc
                param_index += 1
                i += 2
                continue
            parts.append(ch)
            i += 1

        if param_index != len(parameters):  # pragma: no cover - defensive
            raise ValueError("parameter count does not match placeholders")

        return "".join(parts), bound_params


    class SQLAlchemyAsyncCursorResult:
        """Wrapper around SQLAlchemy result for unified interface."""

        def __init__(self, result):
            self._result = result

        def fetchall(self):
            return self._result.fetchall()

        def fetchone(self):
            return self._result.fetchone()

        @property
        def rowcount(self):
            return self._result.rowcount

        def mappings(self):
            return self._result.mappings()

        @property
        def lastrowid(self) -> int | None:
            return getattr(self._result, 'lastrowid', None)
    
    
    class SQLAlchemyAsyncSessionWrapper:
        """Wrapper around SQLAlchemy AsyncSession for unified interface."""
        
        def __init__(self, session: SQLAlchemyAsyncSession):
            self._session = session
            
        async def __aenter__(self):
            return self
            
        async def __aexit__(self, exc_type, exc, tb):
            if exc_type is None:
                await self._session.commit()
            else:
                await self._session.rollback()
            await self._session.close()
            
        async def execute(self, sql: str, parameters=None):
            statement = sql
            bound_parameters: Mapping[str, object] | None = None

            if parameters is None:
                bound_parameters = {}
            elif isinstance(parameters, Mapping):
                bound_parameters = dict(parameters)
            elif isinstance(parameters, Sequence):
                statement, bound_parameters = _prepare_sqlalchemy_statement(
                    sql, list(parameters)
                )
            else:  # pragma: no cover - defensive
                statement, bound_parameters = _prepare_sqlalchemy_statement(sql, [parameters])

            result = await self._session.execute(text(statement), bound_parameters)
            return SQLAlchemyAsyncCursorResult(result)
            
        async def commit(self):
            await self._session.commit()
            
        async def rollback(self):
            await self._session.rollback()
    
    
    class SQLAlchemyAsyncEngineWrapper:
        """Wrapper around SQLAlchemy AsyncEngine for unified interface."""
        
        def __init__(self, engine: SQLAlchemyAsyncEngine):
            self._engine = engine
            
        @asynccontextmanager
        async def begin(self):
            async with self._engine.begin() as conn:
                session = SQLAlchemyAsyncSessionWrapper(SQLAlchemyAsyncSession(bind=conn))
                yield session
                
        def session_factory(self):
            def _session_factory():
                session = SQLAlchemyAsyncSession(self._engine)
                return SQLAlchemyAsyncSessionWrapper(session)
            return _session_factory
            
        async def dispose(self):
            class _PoolCloseErrorFilter(logging.Filter):
                def filter(self, record: logging.LogRecord) -> bool:
                    try:
                        msg = record.getMessage()
                    except Exception:
                        return True
                    if "Exception closing connection" in msg:
                        return False
                    if "unable to perform operation" in msg and "handler is closed" in msg:
                        return False
                    return True

            filter_ = _PoolCloseErrorFilter()
            loggers = (
                logging.getLogger("sqlalchemy.pool"),
                logging.getLogger("sqlalchemy.pool.impl.AsyncAdaptedQueuePool"),
            )
            for lg in loggers:
                lg.addFilter(filter_)
            try:
                await self._engine.dispose()
            finally:
                for lg in loggers:
                    try:
                        lg.removeFilter(filter_)
                    except Exception:
                        pass


def _create_sqlite_connection(dsn: str) -> sqlite3.Connection:
    if dsn in {"sqlite:///:memory:", "sqlite+memory://"}:
        conn = sqlite3.connect(":memory:", check_same_thread=False)
    elif dsn.startswith("sqlite:///"):
        path = dsn.removeprefix("sqlite:///") or ":memory:"
        conn = sqlite3.connect(path, check_same_thread=False)
    else:
        raise ValueError(f"Unsupported DSN for builtin engine: {dsn}")
    conn.row_factory = sqlite3.Row
    return conn


def create_async_engine(settings: DatabaseSettings) -> AsyncEngine:
    """Create an async engine for SQLite (testing) or MariaDB/MySQL (production)."""
    
    dsn = settings.dsn
    
    # Handle SQLite DSNs (for testing)
    if dsn.startswith(("sqlite://", "sqlite+memory://")):
        connection = _create_sqlite_connection(dsn)
        return AsyncEngine(connection)
    
    # Handle MariaDB/MySQL DSNs (for production)
    if dsn.startswith(("mariadb://", "mysql://")):
        if not SQLALCHEMY_AVAILABLE:
            raise RuntimeError(
                "SQLAlchemy is required for MariaDB/MySQL connections. "
                "Please install it with: pip install sqlalchemy aiomysql"
            )
        
        # Convert mariadb:// to mysql+aiomysql:// for SQLAlchemy
        if dsn.startswith("mariadb://"):
            sqlalchemy_dsn = dsn.replace("mariadb://", "mysql+aiomysql://", 1)
        else:
            sqlalchemy_dsn = dsn.replace("mysql://", "mysql+aiomysql://", 1)
        
        # Create SQLAlchemy async engine
        sqlalchemy_engine = sqlalchemy_create_async_engine(
            sqlalchemy_dsn,
            **settings.engine_options(),
        )
        
        return SQLAlchemyAsyncEngineWrapper(sqlalchemy_engine)
    
    # Fallback for unsupported DSNs
    raise ValueError(f"Unsupported DSN: {dsn}")


def create_session_factory(engine: AsyncEngine):
    """Expose a callable producing ``AsyncSession`` instances."""

    return engine.session_factory()


__all__ = [
    "AsyncCursorResult",
    "AsyncEngine", 
    "AsyncSession",
    "create_async_engine",
    "create_session_factory",
]

# Add SQLAlchemy classes to exports if available
if SQLALCHEMY_AVAILABLE:
    __all__.extend([
        "SQLAlchemyAsyncEngineWrapper",
        "SQLAlchemyAsyncSessionWrapper", 
        "SQLAlchemyAsyncCursorResult",
    ])
