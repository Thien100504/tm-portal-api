"""
Rules behind the insights: workload level, health score and the insight cards.
"""

from app.modules.ai.schemas import (
    ActiveSprintInsight,
    InsightCard,
    TeamMemberInsight,
)

# ──────────────────────────────────────────────────────────────────────────────
# Private helpers
# ──────────────────────────────────────────────────────────────────────────────


def _workload_level(active_task_count: int) -> str:
    if active_task_count == 0:
        return "low"
    if active_task_count <= 3:
        return "normal"
    if active_task_count <= 6:
        return "high"
    return "critical"


def _compute_health_score(
    total_tasks: int,
    done_tasks: int,
    overdue_tasks: int,
    blocked_tasks: int,
    has_active_sprint: bool,
    sprint_rate: float | None,
    sprint_on_track: bool,
    workload_counts: list[int],
) -> int:
    score = 100

    if total_tasks == 0:
        return 75  # neutral while there are no tasks

    # Overdue penalty: -3 points per 5% overdue rate (max -25)
    overdue_rate = overdue_tasks / total_tasks
    score -= min(25, int(overdue_rate * 60))

    # Blocked penalty: -3 points per blocked task (max -15)
    score -= min(15, blocked_tasks * 3)

    # Sprint: no sprint while the project is running → -10
    if not has_active_sprint and done_tasks < total_tasks:
        score -= 10

    # Sprint behind schedule → -15
    if not sprint_on_track:
        score -= 15

    # Low completion rate although the project has been running for a while → -10
    if total_tasks >= 5 and done_tasks / total_tasks < 0.2:
        score -= 10

    # Team imbalance: max workload > 3x min (and min > 0) → -5
    active_counts = [c for c in workload_counts if c > 0]
    if len(active_counts) >= 2:
        if max(active_counts) > min(active_counts) * 3 + 2:
            score -= 5

    return max(0, min(100, score))


def _health_label(score: int) -> tuple[str, str]:
    """Returns (i18n_key, color). Frontend translates the key via ai_insights.health_label.{key}."""
    if score >= 80:
        return "excellent", "green"
    if score >= 60:
        return "good", "blue"
    if score >= 40:
        return "at_risk", "yellow"
    return "critical", "red"


def _insight(
    card_type: str,
    title_key: str,
    description_key: str,
    metric: str | None = None,
    description_params: dict | None = None,
) -> "InsightCard":
    """
    Helper: build an InsightCard where title/description fall back to the i18n key itself.
    This avoids any hardcoded natural language on the backend — the frontend is fully
    responsible for translating via t(title_key) / t(description_key, params).
    """
    return InsightCard(
        type=card_type,
        # Use the key as the fallback value — language-neutral and debuggable
        title=title_key,
        description=description_key,
        metric=metric,
        title_key=title_key,
        description_key=description_key,
        description_params=description_params,
    )


def _build_insights(
    total_tasks: int,
    done_tasks: int,
    overdue_tasks: int,
    blocked_tasks: int,
    in_progress_tasks: int,
    has_active_sprint: bool,
    active_sprint: ActiveSprintInsight | None,
    team_insights: list[TeamMemberInsight],
    completion_rate: float,
) -> list[InsightCard]:
    """
    Build the list of InsightCards.
    All natural language is delegated to the frontend via title_key / description_key.
    No Vietnamese (or any human language) is hardcoded here.
    """
    cards: list[InsightCard] = []

    if total_tasks == 0:
        cards.append(
            _insight(
                card_type="info",
                title_key="ai_insights.cards.no_tasks.title",
                description_key="ai_insights.cards.no_tasks.description",
            )
        )
        return cards

    # ── Completion rate ───────────────────────────────────────────────
    completion_pct = int(completion_rate)
    if completion_rate >= 70:
        cards.append(
            _insight(
                card_type="success",
                title_key="ai_insights.cards.completion_good.title",
                description_key="ai_insights.cards.completion_good.description",
                metric=f"{completion_pct}%",
                description_params={"rate": completion_pct},
            )
        )
    elif completion_rate < 30 and total_tasks >= 5:
        cards.append(
            _insight(
                card_type="warning",
                title_key="ai_insights.cards.completion_low.title",
                description_key="ai_insights.cards.completion_low.description",
                metric=f"{completion_pct}%",
                description_params={"rate": completion_pct},
            )
        )

    # ── Overdue ───────────────────────────────────────────────────────
    if overdue_tasks > 0:
        overdue_pct = int(overdue_tasks / total_tasks * 100)
        card_type = "risk" if overdue_pct > 20 else "warning"
        cards.append(
            _insight(
                card_type=card_type,
                title_key="ai_insights.cards.overdue.title",
                description_key="ai_insights.cards.overdue.description",
                metric=str(overdue_tasks),
                description_params={"count": overdue_tasks, "pct": overdue_pct},
            )
        )
    else:
        cards.append(
            _insight(
                card_type="success",
                title_key="ai_insights.cards.no_overdue.title",
                description_key="ai_insights.cards.no_overdue.description",
            )
        )

    # ── Blocked ───────────────────────────────────────────────────────
    if blocked_tasks > 0:
        cards.append(
            _insight(
                card_type="warning",
                title_key="ai_insights.cards.blocked.title",
                description_key="ai_insights.cards.blocked.description",
                metric=str(blocked_tasks),
                description_params={"count": blocked_tasks},
            )
        )

    # ── Sprint ────────────────────────────────────────────────────────
    if not has_active_sprint:
        cards.append(
            _insight(
                card_type="info",
                title_key="ai_insights.cards.no_sprint.title",
                description_key="ai_insights.cards.no_sprint.description",
            )
        )
    elif active_sprint:
        sprint_pct = int(active_sprint.completion_rate)
        if not active_sprint.is_on_track:
            cards.append(
                _insight(
                    card_type="risk",
                    title_key="ai_insights.cards.sprint_behind.title",
                    description_key="ai_insights.cards.sprint_behind.description",
                    metric=f"{sprint_pct}%",
                    description_params={
                        "name": active_sprint.sprint_name,
                        "rate": sprint_pct,
                    },
                )
            )
        elif (
            active_sprint.days_remaining is not None
            and active_sprint.days_remaining <= 2
        ):
            cards.append(
                _insight(
                    card_type="warning",
                    title_key="ai_insights.cards.sprint_ending.title",
                    description_key="ai_insights.cards.sprint_ending.description",
                    # metric is a plain number — frontend formats with unit via i18n
                    metric=str(active_sprint.days_remaining),
                    description_params={
                        "name": active_sprint.sprint_name,
                        "days": active_sprint.days_remaining,
                        "rate": sprint_pct,
                    },
                )
            )
        else:
            cards.append(
                _insight(
                    card_type="success",
                    title_key="ai_insights.cards.sprint_on_track.title",
                    description_key="ai_insights.cards.sprint_on_track.description",
                    metric=f"{sprint_pct}%",
                    description_params={
                        "name": active_sprint.sprint_name,
                        "rate": sprint_pct,
                    },
                )
            )

    # ── Team workload ─────────────────────────────────────────────────
    critical_members = [m for m in team_insights if m.workload_level == "critical"]
    if critical_members:
        names = ", ".join(m.full_name.split()[0] for m in critical_members[:2])
        cards.append(
            _insight(
                card_type="warning",
                title_key="ai_insights.cards.overloaded_member.title",
                description_key="ai_insights.cards.overloaded_member.description",
                metric=str(len(critical_members)),
                description_params={"names": names, "count": len(critical_members)},
            )
        )

    overdue_members = [m for m in team_insights if m.overdue_count > 2]
    if overdue_members:
        member_name = overdue_members[0].full_name.split()[0]
        cards.append(
            _insight(
                card_type="risk",
                title_key="ai_insights.cards.member_overdue.title",
                description_key="ai_insights.cards.member_overdue.description",
                metric=str(overdue_members[0].overdue_count),
                description_params={
                    "name": member_name,
                    "count": overdue_members[0].overdue_count,
                },
            )
        )

    return cards
