"""Global pytest configuration — isolates tests from .env secrets, Supabase, and live Gemini quota."""

import os
import sys
from pathlib import Path

import pytest

# Ensure backend root is importable regardless of pytest invocation mode
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# Force in-memory SQLite and clear external API secrets before importing app modules
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["UPSTASH_REDIS_REST_URL"] = ""
os.environ["UPSTASH_REDIS_REST_TOKEN"] = ""
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_EVAL_API"] = "false"
os.environ["TMS_API_KEY"] = ""
os.environ["TMS_WEBHOOK_SECRET"] = ""
os.environ["GEMINI_API_KEY"] = ""
os.environ["GEMINI_API_KEYS"] = ""
for key in list(os.environ.keys()):
    if key.startswith("GEMINI_API_KEY") and key[len("GEMINI_API_KEY"):].isdigit():
        os.environ[key] = ""


@pytest.fixture(autouse=True)
def _reset_caches():
    from app.core.redis_client import _local_cache, _local_retry_queue

    _local_cache.clear()
    _local_retry_queue.clear()
    yield
    _local_cache.clear()
    _local_retry_queue.clear()
