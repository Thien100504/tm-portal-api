"""
One place that picks the AI endpoint and the model for every AI feature.

Any OpenAI-compatible endpoint works: NVIDIA (used whenever NVIDIA_API_KEY is
set), OpenAI, or a self-hosted server such as Ollama through OPENAI_BASE_URL.
AI_CHAT_MODEL / AI_TASK_MODEL override the models, so a model that the
provider retires is a config change instead of a code change.
"""

import json
import logging
import re
import uuid
from typing import Any

from openai import AsyncOpenAI, OpenAI

from app.config import get_settings

logger = logging.getLogger(__name__)

# Default for NVIDIA's hosted catalog (build.nvidia.com): free endpoint, function
# calling and structured output, ~5 s per task breakdown in Vietnamese. Measured
# alternatives: mistralai/mistral-large-4-1t-a52b gives similar answers in ~40 s;
# z-ai/glm-5.3-flash had a queue of thousands of requests on the free endpoint.
NVIDIA_CHAT_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
NVIDIA_TASK_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"

# The chatbot may chain tool calls (find a task, then update it) up to this many times
MAX_TOOL_ROUNDS = 5

# Han, kana and hangul. The models sometimes slip Chinese words into a
# Vietnamese reply; neither language we answer in uses them.
_FOREIGN_SCRIPT = re.compile("[぀-ヿ㐀-䶿一-鿿가-힯豈-﫿]")

# Prompt line for jobs whose reply is shown as is
SCRIPT_RULE = (
    "Write only in that language, in its normal alphabet: never use Chinese, "
    "Japanese or Korean characters, not even a single word."
)


def drop_foreign_script(text: str) -> str:
    """The text without Chinese, Japanese or Korean characters.

    The chat reply is streamed as it comes, so it cannot be asked for again like
    the insights summary: a slipped-in word ("gợi ý một deadline合理") is dropped
    instead, which leaves the Vietnamese sentence readable."""
    return _FOREIGN_SCRIPT.sub("", text) if text else text


def has_foreign_script(*texts: str | None) -> bool:
    """True when any text holds Chinese, Japanese or Korean characters."""
    return any(t and _FOREIGN_SCRIPT.search(t) for t in texts)


def is_configured() -> bool:
    settings = get_settings()
    return bool(settings.NVIDIA_API_KEY or settings.OPENAI_API_KEY)


def _endpoint() -> tuple[str | None, str]:
    settings = get_settings()
    if settings.NVIDIA_API_KEY:
        return settings.NVIDIA_BASE_URL, settings.NVIDIA_API_KEY
    return settings.OPENAI_BASE_URL or None, settings.OPENAI_API_KEY


def _model(override: str, nvidia_default: str) -> str:
    settings = get_settings()
    if override:
        return override
    return nvidia_default if settings.NVIDIA_API_KEY else settings.OPENAI_MODEL_NAME


def chat_model() -> str:
    """Model for the project chatbot (streams text and calls tools)."""
    return _model(get_settings().AI_CHAT_MODEL, NVIDIA_CHAT_MODEL)


def task_model() -> str:
    """Model for JSON jobs: insights, task breakdown, story point estimates."""
    return _model(get_settings().AI_TASK_MODEL, NVIDIA_TASK_MODEL)


def max_tokens() -> int:
    return get_settings().AI_MAX_TOKENS


def task_options() -> dict[str, Any]:
    """
    Extra request options for JSON jobs. Nemotron thinks before it answers by
    default; for a JSON reply in Vietnamese that thinking alone can use the whole
    max_tokens budget, so the reply is cut before any JSON comes out. JSON jobs
    do not need it, so turn it off (about 15x fewer tokens, same answer).
    Other models would reject the unknown field, so it is sent to Nemotron only.
    """
    if get_settings().NVIDIA_API_KEY and task_model().startswith("nvidia/nemotron"):
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": False}}}
    return {}


def async_client() -> AsyncOpenAI:
    base_url, api_key = _endpoint()
    return AsyncOpenAI(base_url=base_url, api_key=api_key)


def sync_client() -> OpenAI:
    base_url, api_key = _endpoint()
    return OpenAI(base_url=base_url, api_key=api_key)


def warn_if_truncated(finish_reason: str | None, feature: str) -> None:
    """A reply cut at max_tokens looks like a broken model; say what really happened."""
    if finish_reason == "length":
        logger.warning(
            "AI %s reply was cut at max_tokens=%s; raise AI_MAX_TOKENS",
            feature,
            max_tokens(),
        )


_THINK_BLOCK = re.compile(r"<think>.*?(?:</think>|$)", re.DOTALL)
_CODE_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def strip_reasoning(text: str | None) -> str:
    """Remove <think>...</think> blocks that reasoning models put before the answer."""
    return _THINK_BLOCK.sub("", text or "").strip()


def parse_json(text: str | None) -> Any:
    """
    Read the JSON value a model replied with, tolerating reasoning blocks,
    markdown fences and chatter around it. Raises ValueError when there is none.
    """
    content = strip_reasoning(text)
    fence = _CODE_FENCE.search(content)
    if fence:
        content = fence.group(1).strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (content.find("{"), content.find("[")) if i != -1]
    if not starts:
        raise ValueError("AI reply contains no JSON")
    value, _ = json.JSONDecoder().raw_decode(content[min(starts) :])
    return value


def _partial_tag_length(text: str, tag: str) -> int:
    """How many trailing characters of text could be the start of tag."""
    for n in range(min(len(tag) - 1, len(text)), 0, -1):
        if tag.startswith(text[-n:]):
            return n
    return 0


class _BlockFilter:
    """Drops <OPEN>...</CLOSE> blocks from a streamed reply, even when a tag is
    split across chunks; keeps the dropped text in `captured`."""

    OPEN = ""
    CLOSE = ""

    def __init__(self) -> None:
        self._pending = ""
        self._inside = False
        self._block = ""
        self.captured: list[str] = []

    def feed(self, chunk: str) -> str:
        """Add a streamed chunk; return the part that is safe to show."""
        self._pending += chunk
        visible: list[str] = []
        while True:
            tag = self.CLOSE if self._inside else self.OPEN
            idx = self._pending.find(tag)
            if idx != -1:
                if self._inside:
                    self.captured.append(self._block + self._pending[:idx])
                    self._block = ""
                else:
                    visible.append(self._pending[:idx])
                self._pending = self._pending[idx + len(tag) :]
                self._inside = not self._inside
                continue
            keep = _partial_tag_length(self._pending, tag)
            cut = len(self._pending) - keep
            if self._inside:
                self._block += self._pending[:cut]
            else:
                visible.append(self._pending[:cut])
            self._pending = self._pending[cut:]
            return "".join(visible)

    def flush(self) -> str:
        """Return what is left once the stream ends (an unclosed block is captured)."""
        if self._inside:
            self.captured.append(self._block + self._pending)
            rest = ""
        else:
            rest = self._pending
        self._pending, self._block, self._inside = "", "", False
        return rest


class ReasoningFilter(_BlockFilter):
    """Drops <think>...</think> from a streamed reply, even when a tag is split across chunks."""

    OPEN = "<think>"
    CLOSE = "</think>"


class ToolCallTextFilter(_BlockFilter):
    """
    Some models (Nemotron, Qwen) sometimes write a tool call as text instead of
    calling it: <tool_call><function=create_sprint><parameter=name>Sprint 1
    </parameter></function></tool_call>. That text must never reach the user;
    parse_text_tool_calls turns the captured blocks into real calls.
    """

    OPEN = "<tool_call>"
    CLOSE = "</tool_call>"


_XML_FUNCTION = re.compile(r"<function=([\w.-]+)>(.*?)(?:</function>|$)", re.DOTALL)
_XML_PARAMETER = re.compile(
    r"<parameter=([\w.-]+)>(.*?)(?:</parameter>|(?=<parameter=)|$)", re.DOTALL
)


def parse_text_tool_calls(blocks: list[str], allowed: set[str]) -> list[dict]:
    """Tool calls written as text (XML or JSON style) -> OpenAI-style calls.
    Only tools offered to the model are kept."""
    calls = []
    for block in blocks:
        found: list[tuple[str, dict]] = []
        for name, body in _XML_FUNCTION.findall(block):
            args = {key: value.strip() for key, value in _XML_PARAMETER.findall(body)}
            found.append((name, args))
        if not found:
            try:
                data = json.loads(block.strip())
            except json.JSONDecodeError:
                data = None
            if isinstance(data, dict) and isinstance(data.get("name"), str):
                args = data.get("arguments") or data.get("parameters") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                found.append((data["name"], args if isinstance(args, dict) else {}))
        for name, args in found:
            if name in allowed:
                calls.append(
                    {
                        "id": f"call_{uuid.uuid4().hex[:24]}",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps(args, ensure_ascii=False),
                        },
                    }
                )
    return calls
