import json
import logging
from typing import Any

from app.core.config import settings

logger = logging.getLogger("ndr_rescue.redis")

METRICS_CACHE_PREFIX = "ndr:dashboard:metrics"
METRICS_WINDOWS = ("all", "today", "24h", "7d")
METRICS_TTL_SECONDS = 60
AI_RETRY_QUEUE_KEY = "ndr:ai:retry_queue"

_redis_client = None
_local_cache: dict[str, Any] = {}
_local_retry_queue: list[dict[str, Any]] = []


def _metrics_key(window: str = "all") -> str:
    return f"{METRICS_CACHE_PREFIX}:{window}"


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


def get_cached_metrics(window: str = "all") -> dict[str, Any] | None:
    key = _metrics_key(window)
    redis = get_redis()
    if redis is not None:
        try:
            raw = redis.get(key)
            if raw:
                return json.loads(raw) if isinstance(raw, str) else raw
            return None
        except Exception as exc:
            logger.warning("[REDIS] GET metrics failed: %s", exc)
    return _local_cache.get(key)


def set_cached_metrics(data: dict[str, Any], window: str = "all") -> None:
    key = _metrics_key(window)
    _local_cache[key] = data
    redis = get_redis()
    if redis is not None:
        try:
            redis.set(key, json.dumps(data), ex=METRICS_TTL_SECONDS)
        except Exception as exc:
            logger.warning("[REDIS] SET metrics failed: %s", exc)


def invalidate_metrics_cache() -> None:
    keys = [_metrics_key(w) for w in METRICS_WINDOWS]
    for k in keys:
        _local_cache.pop(k, None)
    redis = get_redis()
    if redis is not None:
        try:
            for k in keys:
                redis.delete(k)
        except Exception as exc:
            logger.warning("[REDIS] DEL metrics failed: %s", exc)


def enqueue_ai_retry(conversation_id: str, message_text: str, attempt: int = 1) -> None:
    """Push a failed AI turn onto the Redis retry queue (falls back to memory if Redis is down)."""
    job = {"conversation_id": conversation_id, "message_text": message_text, "attempt": attempt}
    redis = get_redis()
    if redis is not None:
        try:
            redis.rpush(AI_RETRY_QUEUE_KEY, json.dumps(job))
            logger.info("[REDIS] Enqueued AI retry conv=%s attempt=%d", conversation_id, attempt)
            return
        except Exception as exc:
            logger.warning("[REDIS] RPUSH retry failed, using local queue: %s", exc)
    _local_retry_queue.append(job)


def dequeue_ai_retry() -> dict[str, Any] | None:
    """Pop the oldest failed AI retry job from Redis (or local fallback queue)."""
    redis = get_redis()
    if redis is not None:
        try:
            raw = redis.lpop(AI_RETRY_QUEUE_KEY)
            if raw:
                return json.loads(raw) if isinstance(raw, str) else raw
            return None
        except Exception as exc:
            logger.warning("[REDIS] LPOP retry failed: %s", exc)
    if _local_retry_queue:
        return _local_retry_queue.pop(0)
    return None


def get_ai_retry_queue_depth() -> int:
    """Return current number of pending AI retry jobs in Redis (or local fallback queue)."""
    redis = get_redis()
    if redis is not None:
        try:
            return int(redis.llen(AI_RETRY_QUEUE_KEY) or 0)
        except Exception as exc:
            logger.warning("[REDIS] LLEN retry failed: %s", exc)
    return len(_local_retry_queue)
