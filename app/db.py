from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.observability import ObservedPool, observe_engine

settings = get_settings()
engine = create_async_engine(
    settings.database_url,
    poolclass=ObservedPool,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout,
    pool_pre_ping=True,
    connect_args={
        "connect_timeout": 5,
        "application_name": settings.db_application_name,
        "options": (
            f"-c statement_timeout={settings.db_statement_timeout_ms} "
            f"-c lock_timeout={settings.db_lock_timeout_ms} "
            "-c idle_in_transaction_session_timeout=15000 -c timezone=UTC"
        ),
    },
)
session_factory = async_sessionmaker(engine, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session


observe_engine(engine)
