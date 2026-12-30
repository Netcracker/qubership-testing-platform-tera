from __future__ import annotations

import threading

from src.core.test_scheduler import PriorityTestScheduler


def test_existing_analysis_jobs_are_scheduled_before_new_analysis_jobs() -> None:
    scheduler = PriorityTestScheduler(max_workers=1)
    first_started = threading.Event()
    release_first = threading.Event()
    order: list[str] = []

    def existing_first() -> None:
        first_started.set()
        assert release_first.wait(timeout=5)
        order.append("existing-1")

    first = scheduler.submit("existing", existing_first)
    assert first_started.wait(timeout=5)
    scheduler.note_new_analysis()
    new_job = scheduler.submit("new", lambda: order.append("new"))
    existing_job = scheduler.submit("existing", lambda: order.append("existing-2"))
    release_first.set()

    first.result(timeout=5)
    existing_job.result(timeout=5)
    new_job.result(timeout=5)

    assert order == ["existing-1", "existing-2", "new"]


def test_scheduler_enforces_global_worker_limit_and_fair_analysis_lanes() -> None:
    scheduler = PriorityTestScheduler(max_workers=1)
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    order: list[str] = []

    def blocker() -> None:
        blocker_started.set()
        assert release_blocker.wait(timeout=5)

    running_job = scheduler.submit("running", blocker)
    assert blocker_started.wait(timeout=5)
    queued_jobs = [
        scheduler.submit("analysis-a", lambda: order.append("a-0")),
        scheduler.submit("analysis-a", lambda: order.append("a-1")),
        scheduler.submit("analysis-a", lambda: order.append("a-2")),
        scheduler.submit("analysis-b", lambda: order.append("b-0")),
    ]
    release_blocker.set()
    running_job.result(timeout=5)
    for future in queued_jobs:
        future.result(timeout=5)

    assert order == ["a-0", "b-0", "a-1", "a-2"]


def test_scheduler_never_runs_more_jobs_than_configured_workers() -> None:
    scheduler = PriorityTestScheduler(max_workers=2)
    lock = threading.Lock()
    first_two_started = threading.Event()
    release_jobs = threading.Event()
    running = 0
    max_running = 0

    def job() -> None:
        nonlocal running, max_running
        with lock:
            running += 1
            max_running = max(max_running, running)
            if running == 2:
                first_two_started.set()
        assert release_jobs.wait(timeout=5)
        with lock:
            running -= 1

    futures = [scheduler.submit(f"analysis-{index}", job) for index in range(4)]
    assert first_two_started.wait(timeout=5)
    release_jobs.set()
    for future in futures:
        future.result(timeout=5)

    assert max_running == 2


def test_new_analysis_prioritizes_only_lanes_with_running_jobs() -> None:
    scheduler = PriorityTestScheduler(max_workers=2)
    running_count = 0
    running_lock = threading.Lock()
    both_running = threading.Event()
    release_running = threading.Event()
    order: list[str] = []

    def blocker() -> None:
        nonlocal running_count
        with running_lock:
            running_count += 1
            if running_count == 2:
                both_running.set()
        assert release_running.wait(timeout=5)

    active_a = scheduler.submit("active-a", blocker)
    active_b = scheduler.submit("active-b", blocker)
    assert both_running.wait(timeout=5)
    active_jobs = [
        scheduler.submit("active-a", lambda: order.append("active-a-next")),
        scheduler.submit("active-a", lambda: order.append("active-a-following")),
        scheduler.submit("active-b", lambda: order.append("active-b-next")),
    ]
    new_job = scheduler.submit("new-analysis", lambda: order.append("new"))
    scheduler.note_new_analysis()
    release_running.set()
    for future in (active_a, active_b, *active_jobs, new_job):
        future.result(timeout=5)

    assert order[:2] == ["active-a-next", "active-b-next"]
    assert order[2] == "new"
    assert order[3] == "active-a-following"


def test_cancelling_analysis_removes_queued_jobs_but_not_running_jobs() -> None:
    scheduler = PriorityTestScheduler(max_workers=1)
    running = threading.Event()
    release_running = threading.Event()
    other_finished = threading.Event()

    def blocker() -> None:
        running.set()
        assert release_running.wait(timeout=5)

    active = scheduler.submit("cancelled-analysis", blocker)
    assert running.wait(timeout=5)
    queued = scheduler.submit("cancelled-analysis", lambda: None)
    unrelated = scheduler.submit("other-analysis", other_finished.set)

    scheduler.cancel_analysis("cancelled-analysis")

    assert queued.cancelled()
    release_running.set()
    active.result(timeout=5)
    unrelated.result(timeout=5)
    assert other_finished.is_set()
