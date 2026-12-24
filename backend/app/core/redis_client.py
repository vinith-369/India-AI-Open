import json
import logging
from typing import Any

from app.core.config import settings

logger = logging.getLogger("ndr_rescue.redis")

METRICS_CACHE_KEY = "ndr:dashboard:metrics"
METRICS_TTL_SECONDS = 300

_redis_client = None
_local_cache: dict[str, Any] = {}


def get_redis():
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    if not settings.upstash_redis_rest_url or not settings.upstash_redis_rest_token:
        return None
    try:
        from upstash_redis import Redis

        _redis_client = Redis(
            url=settings.upstash_redis_rest_url,
            token=settings.upstash_redis_rest_token,
        )
        logger.info("[REDIS] Connected to Upstash Redis")
        return _redis_client
    except Exception as exc:
        logger.warning("[REDIS] Failed to initialize Upstash Redis: %s", exc)
        return None


def get_cached_metrics() -> dict[str, Any] | None:
    redis = get_redis()
    if redis is not None:
        try:
            raw = redis.get(METRICS_CACHE_KEY)
            if raw:
                return json.loads(raw) if isinstance(raw, str) else raw
            return None
        except Exception as exc:
            logger.warning("[REDIS] GET metrics failed: %s", exc)
    return _local_cache.get(METRICS_CACHE_KEY)


def set_cached_metrics(data: dict[str, Any]) -> None:
    _local_cache[METRICS_CACHE_KEY] = data
    redis = get_redis()
    if redis is not None:
        try:
            redis.set(METRICS_CACHE_KEY, json.dumps(data), ex=METRICS_TTL_SECONDS)
        except Exception as exc:
            logger.warning("[REDIS] SET metrics failed: %s", exc)


def invalidate_metrics_cache() -> None:
    _local_cache.pop(METRICS_CACHE_KEY, None)
    redis = get_redis()
    if redis is not None:
        try:
            redis.delete(METRICS_CACHE_KEY)
        except Exception as exc:
            logger.warning("[REDIS] DEL metrics failed: %s", exc)
