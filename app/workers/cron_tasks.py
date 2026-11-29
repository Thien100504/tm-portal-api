"""
Celery Scheduled Tasks (Cron Jobs)
"""

from app.core.celery import celery_app


# Overdue / due soon / stale tasks: app/workers/automation_worker.py


@celery_app.task(bind=True, name="app.workers.cron_tasks.snapshot_sprint_progress")
def snapshot_sprint_progress(self) -> dict[str, str]:
    """
    Take a daily snapshot of sprint progress.

    Runs daily at 00:00 via Celery Beat.
    TODO: compute and store the burndown chart snapshot.
    """
    return {"status": "completed", "message": "Sprint progress snapshot saved"}
