from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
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

    def rowcount(self) -> int:
        return self._cursor.rowcount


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
    class SQLAlchemyAsyncCursorResult:
        """Wrapper around SQLAlchemy result for unified interface."""
        
        def __init__(self, result):
            self._result = result
            
        async def fetchall(self):
            return self._result.fetchall()
            
        async def fetchone(self):
            return self._result.fetchone()
            
        @property
        def rowcount(self):
            return self._result.rowcount
    
    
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
            if parameters is None:
                parameters = {}
            result = await self._session.execute(text(sql), parameters)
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
            await self._engine.dispose()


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
            pool_size=getattr(settings, 'pool_size', 10),
            max_overflow=getattr(settings, 'max_overflow', 5),
            pool_recycle=getattr(settings, 'pool_recycle', 1800),
            echo=getattr(settings, 'echo', False)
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
