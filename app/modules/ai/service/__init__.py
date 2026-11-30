"""
AI service: project insights, metrics and the project assistant chat.

The code lives in the submodules; this package re-exports what the routers
and the worker use.
"""

from .chat import (  # noqa: F401
    CHAT_HISTORY_MESSAGES,
    DEFAULT_TZ,
    GUIDE_RULE,
    IDENTITY_RULE,
    PRODUCT_GUIDE,
    STREAM_HEADERS,
    chat_with_project,
    check_chat_ready,
    now_rule,
    reply_language,
    run_chat,
)
from .insights import get_ai_insights  # noqa: F401
from .metrics import breakdown_assignee, get_ai_metrics, update_metric_feedback  # noqa: F401
from .sessions import create_chat_session, get_chat_messages, get_chat_sessions  # noqa: F401
