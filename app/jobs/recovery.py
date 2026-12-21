"""Keep one bad job from stopping the queue.

The worker takes one job at a time, for memory reasons given in `worker.py`. That
makes two failures expensive, and both happened together in December 2026:

* **A job that never returns.** One `generate` job was still
  "running" 3,022,237 seconds (35 days) later. Every run queued behind it, for every
  client, sat at "Not started" the whole time.
* **A job the worker was killed in the middle of.** Restarting the worker freed the
  queue, but the dead job stayed `doing` in procrastinate and its run stayed
  "Crawling" forever: nothing was going to finish it and nothing said so.

`run_with_deadline` turns the first into a failed run with a reason. The second is
handled by `fail_stalled_jobs`, run once when the worker starts.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable

from app.db import repo
from app.db.base import session_scope
from app.db.models import RunStatus

logger = logging.getLogger(__name__)


async def fail_run(rid: uuid.UUID, stage: str, message: str) -> None:
    """Mark a run failed with `message`, unless it already finished."""
    async with session_scope() as session:
        run = await repo.get_run(session, rid)
        if run is None or RunStatus(run.status).is_terminal:
            return
        await repo.set_status(session, run, RunStatus.FAILED, error=message)
        await repo.record_event(session, rid, stage, message)


async def run_with_deadline(
    rid: uuid.UUID, stage: str, minutes: int, work: Awaitable[None]
) -> None:
    """Await `work`, failing the run if it takes longer than `minutes`.

    Not re-raised. A job that hung once will hang again if procrastinate retries
    it, and the retry would block the queue for a second full deadline.
    """
    try:
        async with asyncio.timeout(minutes * 60):
            await work
    except TimeoutError:
        message = (
            f"Stopped after {minutes} minutes: the {stage} stage did not finish. "
            "Nothing else could run while it was stuck. Use Re-run to try again."
        )
        logger.error("run %s: %s", rid, message)
        await fail_run(rid, stage, message)


def _run_id_of(job) -> uuid.UUID | None:
    raw = (job.task_kwargs or {}).get("run_id")
    try:
        return uuid.UUID(str(raw)) if raw else None
    except ValueError:
        return None


async def fail_stalled_jobs(app) -> int:
    """Close out jobs whose worker died mid-job. Returns how many were closed.

    Stall detection is procrastinate's own: a `doing` job whose worker has stopped
    sending heartbeats. A live worker keeps heartbeating, so this is safe to run
    while another replica is busy.

    Failed rather than retried: the run behind it may have stopped halfway through
    writing pages, and a fresh Re-run is the state the rest of the app understands.
    """
    from procrastinate.jobs import Status

    stalled = list(await app.job_manager.get_stalled_jobs())
    for job in stalled:
        await app.job_manager.finish_job(job, Status.FAILED, delete_job=False)
        rid = _run_id_of(job)
        logger.warning("closed stalled job %s[%s] for run %s", job.task_name, job.id, rid)
        if rid is not None:
            await fail_run(
                rid,
                "failed",
                "Interrupted: the worker stopped while this run was in progress. "
                "Use Re-run to start it again.",
            )
    return len(stalled)
