"""Process-wide priority scheduler for per-test workflow jobs."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import TypeVar, cast

_Result = TypeVar("_Result")
_LOGGER = logging.getLogger("tera")


@dataclass
class _AnalysisLane:
    """Queued jobs and priority for one analysis."""

    high_priority: bool = False
    running: int = 0
    has_run: bool = False
    queued: bool = False
    jobs: deque[tuple[Future[object], Callable[[], object]]] = field(default_factory=deque)


class PriorityTestScheduler:
    """Run test jobs under one process-wide limit with analysis-level fairness."""

    def __init__(self, max_workers: int) -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError("The test scheduler worker limit must be a positive integer.")
        self.max_workers = max_workers
        self._condition = threading.Condition()
        self._lanes: dict[str, _AnalysisLane] = {}
        self._high_priority_lanes: deque[str] = deque()
        self._normal_priority_lanes: deque[str] = deque()
        self._threads = [
            threading.Thread(target=self._worker, name=f"tera-test-worker-{index + 1}", daemon=True)
            for index in range(max_workers)
        ]
        for thread in self._threads:
            thread.start()

    def note_new_analysis(self) -> None:
        """Prioritize the next queued job from analyses already running work."""
        with self._condition:
            for lane in self._lanes.values():
                if lane.has_run:
                    lane.high_priority = True
            self._rebuild_lane_queues()
            self._condition.notify_all()

    def cancel_analysis(self, analysis_id: str) -> None:
        """Remove an analysis's queued tests while leaving running jobs untouched."""
        with self._condition:
            lane = self._lanes.get(analysis_id)
            if lane is None:
                return
            for future, _ in lane.jobs:
                future.cancel()
            lane.jobs.clear()
            self._rebuild_lane_queues()
            if lane.running == 0:
                self._lanes.pop(analysis_id, None)
            self._condition.notify_all()

    def submit(self, analysis_id: str, function: Callable[[], _Result]) -> Future[_Result]:
        """Queue one test without consuming a worker while it waits for admission."""
        future: Future[_Result] = Future()
        erased_function: Callable[[], object] = function
        erased_future = cast(Future[object], future)
        with self._condition:
            lane = self._lanes.setdefault(analysis_id, _AnalysisLane())
            lane.jobs.append((erased_future, erased_function))
            if not lane.queued:
                self._queue_lane(analysis_id, lane)
            self._condition.notify()
        return future

    def _queue_lane(self, analysis_id: str, lane: _AnalysisLane) -> None:
        queue = self._high_priority_lanes if lane.high_priority else self._normal_priority_lanes
        queue.append(analysis_id)
        lane.queued = True

    def _rebuild_lane_queues(self) -> None:
        self._high_priority_lanes.clear()
        self._normal_priority_lanes.clear()
        for analysis_id, lane in self._lanes.items():
            lane.queued = False
            if lane.jobs:
                self._queue_lane(analysis_id, lane)

    def _take_job(self) -> tuple[str, _AnalysisLane, Future[object], Callable[[], object]]:
        while True:
            for queue in (self._high_priority_lanes, self._normal_priority_lanes):
                while queue:
                    analysis_id = queue.popleft()
                    lane = self._lanes.get(analysis_id)
                    if lane is None:
                        continue
                    lane.queued = False
                    if not lane.jobs:
                        continue
                    future, function = lane.jobs.popleft()
                    lane.running += 1
                    lane.high_priority = False
                    lane.has_run = True
                    if lane.jobs:
                        self._queue_lane(analysis_id, lane)
                    return analysis_id, lane, future, function
            self._condition.wait()

    def _worker(self) -> None:
        while True:
            with self._condition:
                analysis_id, lane, future, function = self._take_job()
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(function())
                except BaseException as exc:  # noqa: BLE001  # pylint: disable=broad-exception-caught
                    # Preserve BaseException in the Future just like concurrent.futures does.
                    future.set_exception(exc)
            with self._condition:
                lane.running -= 1
                if lane.running == 0 and not lane.jobs:
                    self._lanes.pop(analysis_id, None)
                self._condition.notify_all()


class _ProcessSchedulerHolder:
    """Hold the process-wide scheduler instance."""

    scheduler: PriorityTestScheduler | None = None


_PROCESS_SCHEDULER_LOCK = threading.Lock()


def get_process_test_scheduler(max_workers: int) -> PriorityTestScheduler:
    """Return the one scheduler configured for this TERA process."""
    with _PROCESS_SCHEDULER_LOCK:
        if _ProcessSchedulerHolder.scheduler is None:
            _ProcessSchedulerHolder.scheduler = PriorityTestScheduler(max_workers)
        elif _ProcessSchedulerHolder.scheduler.max_workers != max_workers:
            _LOGGER.info(
                "Keeping the process test pool at its initialized size; a configuration change applies "
                "to the next process."
            )
        return _ProcessSchedulerHolder.scheduler
