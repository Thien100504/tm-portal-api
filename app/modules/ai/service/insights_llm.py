"""
Has the model reword the insight cards (falls back to the rule-based text).
"""

import logging

from app.modules.ai.schemas import (
    ActiveSprintInsight,
    InsightCard,
    TeamMemberInsight,
)

logger = logging.getLogger(__name__)


async def _call_ai(
    project_name: str,
    health_score: int,
    total_tasks: int,
    done_tasks: int,
    overdue_tasks: int,
    blocked_tasks: int,
    active_sprint: ActiveSprintInsight | None,
    insights: list[InsightCard],
    team_insights: list[TeamMemberInsight],
    is_personal: bool = False,
    lang: str = "vi",
) -> dict:
    """Call NVIDIA / OpenAI API to generate narrative. Returns dict with summary, recommendations, timing, tokens."""

    from app.modules.ai import llm

    if not llm.is_configured():
        return {
            "summary": None,
            "recommendations": [],
            "ai_powered": False,
            "model": "",
        }

    try:
        # Use title_key (language-neutral) to build risk/positive context for the AI prompt.
        # Map i18n keys to readable English labels used inside the prompt.
        KEY_LABEL_EN = {
            "ai_insights.cards.completion_good.title": "good completion rate",
            "ai_insights.cards.completion_low.title": "low completion rate",
            "ai_insights.cards.overdue.title": "overdue tasks",
            "ai_insights.cards.no_overdue.title": "no overdue tasks",
            "ai_insights.cards.blocked.title": "blocked tasks",
            "ai_insights.cards.no_sprint.title": "no active sprint",
            "ai_insights.cards.sprint_behind.title": "sprint behind schedule",
            "ai_insights.cards.sprint_ending.title": "sprint ending soon",
            "ai_insights.cards.sprint_on_track.title": "sprint on track",
            "ai_insights.cards.overloaded_member.title": "overloaded members",
            "ai_insights.cards.member_overdue.title": "member with overdue tasks",
            "ai_insights.cards.no_tasks.title": "no tasks",
        }
        KEY_LABEL_VI = {
            "ai_insights.cards.completion_good.title": "good completion rate",
            "ai_insights.cards.completion_low.title": "low completion rate",
            "ai_insights.cards.overdue.title": "overdue tasks",
            "ai_insights.cards.no_overdue.title": "no overdue tasks",
            "ai_insights.cards.blocked.title": "blocked tasks",
            "ai_insights.cards.no_sprint.title": "no sprint",
            "ai_insights.cards.sprint_behind.title": "sprint behind schedule",
            "ai_insights.cards.sprint_ending.title": "sprint ending soon",
            "ai_insights.cards.sprint_on_track.title": "sprint on track",
            "ai_insights.cards.overloaded_member.title": "overloaded member",
            "ai_insights.cards.member_overdue.title": "member with overdue tasks",
            "ai_insights.cards.no_tasks.title": "no tasks yet",
        }

        is_vi = lang == "vi"
        label_map = KEY_LABEL_VI if is_vi else KEY_LABEL_EN

        def _label(key: str) -> str:
            return label_map.get(key, key.split(".")[-1].replace("_", " "))

        risk_items = [
            _label(c.title_key)
            for c in insights
            if c.title_key and c.type in ("risk", "warning")
        ]
        positive_items = [
            _label(c.title_key) for c in insights if c.title_key and c.type == "success"
        ]

        # ── Build lang-aware prompts ──────────────────────────────────────

        if is_personal:
            if is_vi:
                prompt = f"""You are an intelligent personal productivity assistant. Analyze the personal task data and provide a concise evaluation written in Vietnamese.

TASK DATA:
- Project/category name: {project_name}
- Productivity score: {health_score}/100
- Tasks: {total_tasks} total | {done_tasks} done | {overdue_tasks} overdue | {blocked_tasks} blocked
- Risks found: {", ".join(risk_items) if risk_items else "None"}
- Strengths: {", ".join(positive_items) if positive_items else "None"}

Reply with EXACTLY this JSON format, all text values in Vietnamese (no markdown, no text outside the JSON). {llm.SCRIPT_RULE}
{{"summary": "a 2-3 sentence overall assessment of the work, encouraging and specific", "recommendations": ["concrete, feasible action 1", "action 2", "action 3"]}}"""
            else:
                prompt = f"""You are an intelligent personal productivity assistant. Analyze the personal task data and provide a concise evaluation in English.

TASK DATA:
- Project/Category: {project_name}
- Productivity score: {health_score}/100
- Tasks: {total_tasks} total | {done_tasks} done | {overdue_tasks} overdue | {blocked_tasks} blocked
- Risks detected: {", ".join(risk_items) if risk_items else "None"}
- Positive points: {", ".join(positive_items) if positive_items else "None"}

Reply EXACTLY in the following JSON format, all text values in English (no markdown, no extra text outside JSON). {llm.SCRIPT_RULE}
{{"summary": "2-3 sentences evaluating overall work status, encouraging and specific", "recommendations": ["Actionable recommendation 1", "Actionable recommendation 2", "Actionable recommendation 3"]}}"""
        else:
            # Build context string
            if is_vi:
                sprint_info = "No active sprint"
                no_risk_label = "None"
                on_track_label = "on track"
                off_track_label = "NOT on track"
            else:
                sprint_info = "No active sprint"
                no_risk_label = "None"
                on_track_label = "on track"
                off_track_label = "BEHIND SCHEDULE"

            if active_sprint:
                sprint_info = (
                    f"Sprint '{active_sprint.sprint_name}': "
                    f"{active_sprint.completion_rate:.0f}% done, "
                    f"{active_sprint.days_remaining or 'N/A'} days left, "
                    f"{on_track_label if active_sprint.is_on_track else off_track_label}"
                )

            team_summary_parts = []
            for m in team_insights[:5]:
                team_summary_parts.append(
                    f"{m.full_name}: {m.task_count} active tasks, {m.overdue_count} overdue, workload {m.workload_level}"
                )

            if is_vi:
                prompt = f"""You are an Agile software project management expert. Analyze the project data and provide a concise evaluation written in Vietnamese.

PROJECT DATA:
- Name: {project_name}
- Health score: {health_score}/100
- Tasks: {total_tasks} total | {done_tasks} done | {overdue_tasks} overdue | {blocked_tasks} blocked
- {sprint_info}
- Risks found: {", ".join(risk_items) if risk_items else no_risk_label}
- Strengths: {", ".join(positive_items) if positive_items else no_risk_label}
- Team ({len(team_insights)} members):
{chr(10).join("  " + s for s in team_summary_parts)}

Reply with EXACTLY this JSON format, all text values in Vietnamese (no markdown, no text outside the JSON). {llm.SCRIPT_RULE}
{{"summary": "a 2-3 sentence overall assessment of the project, professional and specific", "recommendations": ["concrete, feasible action 1", "action 2", "action 3"]}}"""
            else:
                prompt = f"""You are an Agile software project management expert. Analyze the project data and provide a concise evaluation in English.

PROJECT DATA:
- Name: {project_name}
- Health score: {health_score}/100
- Tasks: {total_tasks} total | {done_tasks} done | {overdue_tasks} overdue | {blocked_tasks} blocked
- {sprint_info}
- Risks detected: {", ".join(risk_items) if risk_items else no_risk_label}
- Positive points: {", ".join(positive_items) if positive_items else no_risk_label}
- Team ({len(team_insights)} members):
{chr(10).join("  " + s for s in team_summary_parts)}

Reply EXACTLY in the following JSON format, all text values in English (no markdown, no extra text outside JSON). {llm.SCRIPT_RULE}
{{"summary": "2-3 sentences evaluating overall project status, professional and specific", "recommendations": ["Actionable recommendation 1", "Actionable recommendation 2", "Actionable recommendation 3"]}}"""

        import time as _time

        client = llm.async_client()
        model = llm.task_model()

        t0 = _time.monotonic()
        input_tokens = output_tokens = 0
        # A reply with Chinese words in it is asked for once more, then dropped
        # for the rule-based text: it is shown to the user as is.
        for attempt in range(2):
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=llm.max_tokens(),
                temperature=0.4,
                **llm.task_options(),
            )
            usage = response.usage
            if usage:
                input_tokens += usage.prompt_tokens or 0
                output_tokens += usage.completion_tokens or 0

            choice = response.choices[0]
            llm.warn_if_truncated(choice.finish_reason, "insights")
            data = llm.parse_json(choice.message.content)
            if not isinstance(data, dict):
                raise ValueError("AI insights did not return an object")
            summary = data.get("summary")
            summary = summary.strip() if isinstance(summary, str) else ""
            recommendations = data.get("recommendations")
            if not isinstance(recommendations, list):
                recommendations = []
            recommendations = [
                r.strip() for r in recommendations if isinstance(r, str) and r.strip()
            ][:3]
            if not llm.has_foreign_script(summary, *recommendations):
                break
            logger.warning(
                "AI insights reply mixed in a foreign script (try %d)", attempt + 1
            )
        else:
            raise ValueError("AI insights kept writing in a foreign script")
        elapsed_ms = int((_time.monotonic() - t0) * 1000)

        return {
            "summary": summary,
            "recommendations": recommendations,
            "ai_powered": True,
            "model": model,
            "response_time_ms": elapsed_ms,
            "input_tokens": input_tokens or None,
            "output_tokens": output_tokens or None,
        }

    except Exception as exc:
        logger.warning("AI insights call failed: %s", exc)
        return {
            "summary": None,
            "recommendations": [],
            "ai_powered": False,
            "model": "",
        }
