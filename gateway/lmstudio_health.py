"""LM Studio / local-LLM health check utilities for Hermes Gateway.

Provides a lightweight pre-flight check before any LLM call so that:
- If the local server is down, the Gateway returns an immediate user-facing
  error instead of hanging or retrying indefinitely.
- Timeouts are strictly bounded (GET 3 s, POST controlled by callers).
- All outcomes are logged with consistent [LMSTUDIO] prefixes.

Usage in gateway/run.py::_handle_message_with_agent:
    from gateway.lmstudio_health import check_lmstudio_health, LMSTUDIO_DOWN_MSG
    if not await check_lmstudio_health():
        return LMSTUDIO_DOWN_MSG
"""

import asyncio
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Optional

logger = logging.getLogger(__name__)

# Health check timeout (seconds)
HEALTH_CHECK_TIMEOUT = float(os.getenv("LMSTUDIO_HEALTH_TIMEOUT", "3"))
# Minimum seconds between repeated health checks (debounce)
HEALTH_DEBOUNCE = float(os.getenv("LMSTUDIO_HEALTH_DEBOUNCE", "5"))

# User-facing error messages
LMSTUDIO_DOWN_MSG = (
    "⚠️ 로컬 AI 서버(LM Studio)가 실행되지 않았습니다.\n"
    "LM Studio를 실행하고 모델을 로드한 뒤 다시 시도해주세요."
)
LMSTUDIO_TIMEOUT_MSG = (
    "⚠️ AI 응답 시간이 초과되었습니다.\n"
    "모델이 너무 크거나 메모리가 부족할 수 있습니다. 잠시 후 다시 시도해주세요."
)
LMSTUDIO_NO_MODEL_MSG = (
    "⚠️ LM Studio가 실행 중이지만 로드된 모델이 없습니다.\n"
    "LM Studio에서 모델을 로드한 뒤 다시 시도해주세요."
)

# Module-level debounce state
_last_check_time: float = 0.0
_last_check_result: Optional[bool] = None


def _get_base_url() -> str:
    """Return the local LLM base URL from env, stripping trailing slash."""
    return os.getenv("OPENAI_BASE_URL", "http://127.0.0.1:1234/v1").rstrip("/")


def _is_local_url(url: str) -> bool:
    return any(h in url for h in ("localhost", "127.0.0.1", "0.0.0.0", "::1"))


def check_lmstudio_health_sync() -> tuple[bool, str]:
    """Synchronous health check. Returns (ok, reason).

    Checks:
      1. Server reachable at GET /v1/models
      2. At least one model loaded (non-empty data list)

    Logs [LMSTUDIO] prefixed lines for each outcome.
    """
    global _last_check_time, _last_check_result

    base_url = _get_base_url()

    # Only bother health-checking local endpoints.
    if not _is_local_url(base_url):
        return True, "remote"

    now = time.monotonic()
    if _last_check_result is not None and (now - _last_check_time) < HEALTH_DEBOUNCE:
        logger.debug("[LMSTUDIO] health_check=cached result=%s", _last_check_result)
        return _last_check_result, "cached"

    models_url = f"{base_url}/models"
    try:
        req = urllib.request.Request(models_url, method="GET")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=HEALTH_CHECK_TIMEOUT) as resp:
            if resp.status != 200:
                logger.warning("[LMSTUDIO] server_down status=%d", resp.status)
                _last_check_time = now
                _last_check_result = False
                return False, "non-200"

            import json as _json
            body = _json.loads(resp.read())
            models = body.get("data", [])
            if not models:
                logger.warning("[LMSTUDIO] no_model_loaded url=%s", models_url)
                _last_check_time = now
                _last_check_result = None  # special: server up but no model
                return False, "no_model"

        logger.info("[LMSTUDIO] health_check=OK models=%d url=%s", len(models), base_url)
        _last_check_time = now
        _last_check_result = True
        return True, "ok"

    except TimeoutError:
        logger.warning("[LMSTUDIO] server_down reason=timeout url=%s", models_url)
    except urllib.error.URLError as exc:
        logger.warning("[LMSTUDIO] server_down reason=%s url=%s", exc.reason, models_url)
    except Exception as exc:
        logger.warning("[LMSTUDIO] server_down reason=%r url=%s", exc, models_url)

    _last_check_time = now
    _last_check_result = False
    return False, "unreachable"


async def check_lmstudio_health() -> tuple[bool, str]:
    """Async wrapper — runs the sync check in the default executor."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, check_lmstudio_health_sync)


def user_message_for_health(reason: str) -> str:
    """Return the appropriate user-facing message for a failed health check."""
    if reason == "no_model":
        return LMSTUDIO_NO_MODEL_MSG
    return LMSTUDIO_DOWN_MSG
