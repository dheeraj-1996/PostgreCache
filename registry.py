import asyncio
import logging
import asyncpg

logger = logging.getLogger("postgrecache.registry")

REPLICATED_TABLES: set[str] = set()
_dsn: str = ""
_refresh_interval: int = 30

_SYNC_QUERY = """
SELECT srrelid::regclass::text
FROM   pg_subscription_rel
WHERE  srsubstate = 'r'
"""


async def _refresh(pool: asyncpg.Pool) -> None:
    global REPLICATED_TABLES
    try:
        rows = await pool.fetch(_SYNC_QUERY)
        tables = {row[0] for row in rows}
        if tables != REPLICATED_TABLES:
            logger.info("Replicated tables updated: %s", tables)
            REPLICATED_TABLES = tables
    except Exception as exc:
        logger.warning("Registry refresh failed: %s", exc)


async def start_registry(dsn: str, interval: int = 30) -> None:
    """Connect to cache DB and start background refresh loop."""
    global _dsn, _refresh_interval
    _dsn = dsn
    _refresh_interval = interval

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
    await _refresh(pool)

    async def _loop():
        while True:
            await asyncio.sleep(interval)
            await _refresh(pool)

    asyncio.create_task(_loop())
