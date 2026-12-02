"""AI insights: a reply with Chinese words in it is never shown."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.ai import llm
from app.modules.ai.service.insights_llm import _call_ai

CLEAN = {
    "summary": "Dự án đang ổn, không có việc quá hạn.",
    "recommendations": ["Chia lại việc cho đều", "Rà soát sprint"],
}
MIXED = {
    "summary": "Phân bổ công việc không 均衡.",
    "recommendations": ["Võ Kiệt đang 承担 4 công việc"],
}


def _reply(body):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(body, ensure_ascii=False)),
                finish_reason="stop",
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20),
    )


async def _run(*bodies):
    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=[_reply(b) for b in bodies])
    with (
        patch.object(llm, "is_configured", return_value=True),
        patch.object(llm, "async_client", return_value=client),
        patch.object(llm, "task_model", return_value="m"),
        patch.object(llm, "task_options", return_value={}),
    ):
        result = await _call_ai(
            project_name="P",
            health_score=100,
            total_tasks=28,
            done_tasks=18,
            overdue_tasks=0,
            blocked_tasks=0,
            active_sprint=None,
            insights=[],
            team_insights=[],
            lang="vi",
        )
    return result, client.chat.completions.create


def test_has_foreign_script():
    assert llm.has_foreign_script("không 均衡")
    assert llm.has_foreign_script("ok", "こんにちは")
    assert llm.has_foreign_script("한국어")
    assert not llm.has_foreign_script("Tiến độ Sprint 3 đạt 36%, ổn định.", None, "")


@pytest.mark.asyncio
async def test_prompt_forbids_other_scripts():
    _, create = await _run(CLEAN)
    prompt = create.call_args.kwargs["messages"][0]["content"]
    assert llm.SCRIPT_RULE in prompt


@pytest.mark.asyncio
async def test_clean_reply_is_used_as_is():
    result, create = await _run(CLEAN)
    assert create.await_count == 1
    assert result["ai_powered"] is True
    assert result["summary"] == CLEAN["summary"]


@pytest.mark.asyncio
async def test_mixed_reply_is_asked_again():
    result, create = await _run(MIXED, CLEAN)
    assert create.await_count == 2
    assert result["summary"] == CLEAN["summary"]
    assert result["recommendations"] == CLEAN["recommendations"]
    # both calls are counted
    assert result["input_tokens"] == 20 and result["output_tokens"] == 40


@pytest.mark.asyncio
async def test_falls_back_when_it_keeps_mixing():
    result, create = await _run(MIXED, MIXED)
    assert create.await_count == 2
    assert result["ai_powered"] is False
    assert result["summary"] is None
