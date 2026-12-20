"""Catalog cache invalidation. Uses CatalogService's keys: petpooja_catalog_data_{store_id}_{channel}."""

import logging
from typing import Iterable, Optional

import redis.asyncio as redis

logger = logging.getLogger(__name__)


def catalog_cache_pattern(store_id: int) -> str:
    return f"petpooja_catalog_data_{store_id}_*"


async def invalidate_catalog_cache(redis_client: Optional[redis.Redis], store_ids: Iterable[int]) -> None:
    """Delete every channel's cached catalog for these stores. Call it after the DB commit."""
    ids = sorted({int(s) for s in store_ids})
    if not ids:
        return
    if redis_client is None:
        logger.warning("Redis unavailable; catalog cache not cleared for stores %s", ids)
        return
    for store_id in ids:
        try:
            keys = [k async for k in redis_client.scan_iter(match=catalog_cache_pattern(store_id), count=500)]
            if keys:
                await redis_client.delete(*keys)
            logger.info("Cleared %s catalog cache key(s) for store %s", len(keys), store_id)
        except Exception:
            logger.warning("Could not clear the catalog cache for store %s", store_id, exc_info=True)
