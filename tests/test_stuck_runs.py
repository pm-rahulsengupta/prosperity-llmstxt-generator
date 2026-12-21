"""The December 2026 stuck-queue incident, one test per cause.

Runs for every client sat at "Not started" because one generate job hung for 35
days on a worker that takes one job at a time; restarting it left the dead job's
run at "Crawling" forever; every LLM stage fell back while the plan page said "No
LLM key configured" (the key was there, the gateway refused it); and the client
checklist said llms.txt was "not something this tool can generate".
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace

from app.core.components import COMPONENTS, ComponentState
from app.core.presentation import look_for
from app.core.site_state import ComponentStatus
from app.jobs import recovery
from app.llm.client import LLMUsage
from app.llm.stages import plan_crawl
from app.scrape.recon import RobotsInfo, SiteRecon, cluster_urls

ROOT = Path(__file__).resolve().parents[1]


# -- a job that never returns ----------------------------------------------------


async def test_a_job_past_its_deadline_fails_its_run_instead_of_blocking(monkeypatch):
    failed: list[tuple[uuid.UUID, str, str]] = []

    async def record(rid, stage, message):
        failed.append((rid, stage, message))

    monkeypatch.setattr(recovery, "fail_run", record)
    rid = uuid.uuid4()

    # A fraction of a minute, so the test takes ~10ms rather than three hours.
    await recovery.run_with_deadline(rid, "generate", 0.0002, asyncio.sleep(10))

    assert len(failed) == 1
    assert failed[0][0] == rid
    assert failed[0][1] == "generate"
    assert "Re-run" in failed[0][2]


async def test_a_job_inside_its_deadline_is_left_alone(monkeypatch):
    async def must_not_run(*_args):
        raise AssertionError("a finished job was failed")

    monkeypatch.setattr(recovery, "fail_run", must_not_run)
    await recovery.run_with_deadline(uuid.uuid4(), "preflight", 15, asyncio.sleep(0))


def test_both_crawl_tasks_run_under_a_deadline():
    source = (ROOT / "app" / "jobs" / "tasks.py").read_text(encoding="utf-8")
    assert source.count("await run_with_deadline(") == 2


# -- a job its worker died in the middle of ----------------------------------------


async def test_stalled_jobs_are_closed_and_their_runs_failed(monkeypatch):
    rid = uuid.uuid4()
    stalled = SimpleNamespace(id=37, task_name="generate", task_kwargs={"run_id": str(rid)})
    finished: list[tuple[int, str]] = []
    failed: list[uuid.UUID] = []

    class Manager:
        async def get_stalled_jobs(self):
            return [stalled]

        async def finish_job(self, job, status, delete_job):
            finished.append((job.id, status.value))

    async def record(r, _stage, _message):
        failed.append(r)

    monkeypatch.setattr(recovery, "fail_run", record)
    closed = await recovery.fail_stalled_jobs(SimpleNamespace(job_manager=Manager()))

    assert closed == 1
    assert finished == [(37, "failed")]
    assert failed == [rid]


def test_the_worker_sweeps_stalled_jobs_before_taking_work():
    source = (ROOT / "app" / "jobs" / "worker.py").read_text(encoding="utf-8")
    assert source.index("fail_stalled_jobs(app)") < source.index("run_worker_async(")


# -- a refused key reported as a missing one ----------------------------------------


class RefusingClient:
    """Configured, but every call falls back -- what a banned gateway route does."""

    enabled = True

    def __init__(self) -> None:
        self.usage = LLMUsage()

    async def structured(self, *, stage, **_kwargs):
        self.usage.record_fallback(stage, "AuthenticationError: connection banned upstream")
        return None


async def test_a_failed_plan_says_it_failed_rather_than_that_no_key_exists():
    urls = [f"https://example.com/products/item-{i}" for i in range(12)]
    recon = SiteRecon(
        site_url="https://example.com",
        robots=RobotsInfo(fetched=True),
        urls=urls,
        templates=cluster_urls(urls),
    )

    plan = await plan_crawl(RefusingClient(), "", recon, page_cap=20)

    assert plan.source == "heuristic"
    assert "No LLM key configured" not in plan.reasoning
    assert "AuthenticationError" in plan.reasoning


# -- the checklist blaming the tool for a run nobody finished -------------------------


def _missing(artifact: str) -> str:
    component = next(c for c in COMPONENTS if c.artifact == artifact)
    return look_for(ComponentStatus(component, ComponentState.MISSING)).holding


def test_run_built_files_say_a_run_builds_them():
    for artifact in ("llms.txt", "md/", "llms-full.txt"):
        holding = _missing(artifact)
        assert "not something this tool can generate" not in holding.lower()
        assert "run" in holding


def test_llms_full_names_the_box_that_turns_it_on():
    assert "Also build llms-full.txt" in _missing("llms-full.txt")


# -- imports that could never produce llms-full.txt -----------------------------------


def test_an_import_can_ask_for_llms_full():
    form = (ROOT / "templates" / "import.html").read_text(encoding="utf-8")
    route = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
    handler = route.split("async def import_screaming_frog(", 1)[1].split("\nasync def ", 1)[0]

    assert 'name="generate_full"' in form
    assert "generate_full: bool = Form(False)" in handler
    assert "run.generate_full = bool(generate_full)" in handler


def test_the_run_page_says_whether_llms_full_will_be_built():
    page = (ROOT / "templates" / "run.html").read_text(encoding="utf-8")
    assert "run.generate_full" in page
