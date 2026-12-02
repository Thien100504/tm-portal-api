"""
Asynchronous database connection.

Uses async SQLAlchemy 2.0 with the asyncpg driver.
Provides the get_db() dependency for FastAPI.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import get_settings

settings = get_settings()

# Create the async engine with a connection pool
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_pre_ping=True,
)

# Async session factory
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency - provides a database session.

    Commits automatically if there is no error, rolls back on exception,
    and always closes the session when done.

    Always use it as ``Depends(get_db, scope="function")``. With the default
    (request) scope, FastAPI sends the response before this commit runs: a
    request made right after a write could still read the old rows (a
    notification marked read came back unread), and a failed commit was
    never reported (the client had its 200 already). With scope="function"
    the commit runs when the endpoint returns, before the response.
    tests/test_db_scope.py checks every route.

    A streaming response outlives the endpoint, so its generator opens its
    own session (see ``stream_session``) instead of using this one.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


@asynccontextmanager
async def stream_session() -> AsyncGenerator[AsyncSession, None]:
    """A session for the body of a StreamingResponse: get_db's session is
    committed and closed when the endpoint returns, before the stream runs."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
