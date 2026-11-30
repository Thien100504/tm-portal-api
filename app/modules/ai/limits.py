"""Per-user limit on chat messages (each one may call the LLM several times)."""

import logging
import time

import redis.asyncio as aioredis
from fastapi import Depends, HTTPException

from app.config import get_settings
from app.models.user import User
from app.modules.auth.dependencies import get_current_active_user

logger = logging.getLogger(__name__)


async def chat_rate_limit(
    current_user: User = Depends(get_current_active_user),
) -> None:
    """AI_CHAT_PER_MINUTE messages per user per minute, else 429. If Redis is
    down the message goes through (the LLM provider has its own quota)."""
    settings = get_settings()
    key = f"chat:rate:{current_user.id}:{int(time.time() // 60)}"
    try:
        r = aioredis.from_url(settings.REDIS_URL)
        try:
            count = await r.incr(key)
            if count == 1:
                await r.expire(key, 70)
        finally:
            await r.aclose()
    except Exception as exc:
        logger.warning("Chat rate limit skipped, Redis unavailable: %s", exc)
        return
    if count > settings.AI_CHAT_PER_MINUTE:
        raise HTTPException(status_code=429, detail="chatbot.error_too_many_messages")
