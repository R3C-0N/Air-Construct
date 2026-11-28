"""Background simulation run, so the window stays responsive.

Owned by: workstream "ui".

:class:`RunWorker` lives in a QThread. It calls runner.run_case, then post-processes
the case and reports through Qt signals (delivered in the GUI thread). The functions
are injectable for tests.

Two rules keep the window responsive on large cases:

- no VTK in this thread: VTK is not thread safe, and reading the case here while the
  3D view rendered in the GUI thread froze the window on Windows. The case is read by
  a child process (:mod:`airconstruct.postproc`), which writes the summary and the
  grids to disk; the GUI thread loads the grids (:meth:`RunOutcome.load_fields`).
- no Qt signal per log line: a solver log has hundreds of thousands of lines. Lines are
  queued (:meth:`RunWorker.take_log`) and the controller drains them a few times a
  second; :attr:`RunWorker.log_ready` only says the queue is no longer empty.
"""

from __future__ import annotations

import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from ..case import Case


@dataclass
class RunOutcome:
    """Everything the window needs once the run is over."""

    result: object | None = None  # runner.RunResult
    summary: object | None = None  # results.Summary
    regions: dict = field(default_factory=dict)  # {region: pyvista grid}
    errors: list[str] = field(default_factory=list)
    stopped: bool = False
    backend_missing: str | None = None  # why OpenFOAM (or WSL) could not be reached
    resumed: bool = False  # this run continued an earlier, stopped one
    post: object | None = None  # postproc.PostResult whose grids are not loaded yet
    store_id: str | None = None  # its row in the run history, when already recorded

    @property
    def success(self) -> bool:
        return bool(self.result is not None and getattr(self.result, "success", False))

    @property
    def diagnosis(self) -> list:
        """diagnose.Diagnosis items of the run (why it failed or did not converge)."""
        return list(getattr(self.result, "diagnosis", None) or [])

    def load_fields(self) -> list[str]:
        """Load the grids the post-processing child wrote into :attr:`regions` (call it
        from the GUI thread). Returns the error messages (also added to :attr:`errors`)."""
        post, self.post = self.post, None
        if post is None:
            return []
        from ..postproc import load_region_files

        try:
            self.regions = load_region_files(post)
        except Exception as exc:  # noqa: BLE001 - reported to the user
            msg = f"Loading result fields failed: {exc}"
            self.errors.append(msg)
            return [msg]
        return []


def _default_run(case: Case, work_dir: Path, **kwargs):
    """runner.run_case, after checking that OpenFOAM can be reached at all."""
    from ..runner import detect_backend, run_case

    backend = detect_backend()
    ok, msg = backend.available()
    if not ok:
        raise BackendUnavailable(msg)
    kwargs.get("on_log", print)(f"Using {msg}")
    if "cluster" not in kwargs:
        from ..cluster import ClusterConfig

        cluster = ClusterConfig.load()
        kwargs["cluster"] = cluster if cluster.active() and not cluster.problem() else None
    return run_case(case, work_dir, backend=backend, **kwargs)


class BackendUnavailable(RuntimeError):
    """OpenFOAM (or WSL on Windows) is not installed or not found."""


def _default_summarize(case: Case, case_dir: Path):
    from ..results import summarize

    return summarize(case, case_dir)


def _default_load_regions(case_dir: Path) -> dict:
    from ..results import load_regions

    return load_regions(case_dir)


def _default_postprocess(case: Case, case_dir: Path, should_abort: Callable[[], bool]):
    from ..postproc import run_in_child

    return run_in_child(case, case_dir, should_abort)


class RunWorker(QObject):
    log_ready = Signal()  # lines are waiting in take_log() (sent once until drained)
    residual = Signal(int, dict)
    snapshot = Signal(object)  # monitor.Progress, once per iteration
    stage = Signal(str)
    finished = Signal(object)  # RunOutcome

    def __init__(
        self,
        case: Case,
        work_dir: Path,
        run_fn: Callable | None = None,
        summarize_fn: Callable | None = None,
        load_regions_fn: Callable | None = None,
        case_dir: Path | None = None,
        resume: bool = False,
        postprocess_fn: Callable | None = None,
    ) -> None:
        super().__init__()
        self.case = case
        self.work_dir = Path(work_dir)
        self.case_dir = Path(case_dir) if case_dir is not None else None
        self.resume = resume
        self.run_fn = run_fn or _default_run
        # injected summarize / load functions (tests) run here, in this thread; by
        # default the case is post-processed in a child process (no VTK here)
        self.in_thread_post = summarize_fn is not None or load_regions_fn is not None
        self.summarize_fn = summarize_fn or _default_summarize
        self.load_regions_fn = load_regions_fn or _default_load_regions
        self.postprocess_fn = postprocess_fn or _default_postprocess
        self._stop = False
        self._abort = False
        self._lines: list[str] = []
        self._lines_lock = threading.Lock()

    def _log(self, line: str) -> None:
        """Thread safe: queue a log line (no signal per line)."""
        with self._lines_lock:
            first = not self._lines
            self._lines.append(line)
        if first:
            self.log_ready.emit()

    def take_log(self) -> list[str]:
        """Thread safe: the queued log lines, in order (the queue is emptied)."""
        with self._lines_lock:
            lines, self._lines = self._lines, []
        return lines

    def abort(self) -> None:
        """Thread safe: stop the run and kill a post-processing child (window closing)."""
        self._stop = True
        self._abort = True

    def request_stop(self) -> None:
        """Thread safe: the runner polls should_stop()."""
        self._stop = True

    def _error(self, out: RunOutcome, what: str, exc: BaseException) -> None:
        if isinstance(exc, NotImplementedError):
            msg = f"{what} is not implemented yet"
        elif isinstance(exc, BackendUnavailable):
            msg = f"OpenFOAM is not available: {exc}"
            out.backend_missing = str(exc)
            out.errors.append(msg)
            self._log(msg)
            return
        else:
            msg = f"{what} failed: {exc}"
        out.errors.append(msg)
        self._log(msg)
        self._log("".join(traceback.format_exception(exc)).rstrip())

    def _child_error(self, out: RunOutcome, what: str, text: str) -> None:
        msg, _, tb = text.partition("\n")
        msg = f"{what} failed: {msg}"
        out.errors.append(msg)
        self._log(msg)
        if tb:
            self._log(tb)

    def _post_in_child(self, out: RunOutcome, case_dir: Path) -> None:
        try:
            post = self.postprocess_fn(self.case, case_dir, lambda: self._abort)
        except Exception as exc:  # noqa: BLE001
            self._error(out, "Result summary", exc)
            return
        out.summary = post.summary
        if post.summary_error:
            self._child_error(out, "Result summary", post.summary_error)
        if post.regions_error:
            self._child_error(out, "Loading result fields", post.regions_error)
        out.post = post  # the grids are loaded by the GUI thread

    @Slot()
    def run(self) -> None:
        out = RunOutcome()
        try:
            self.stage.emit("Starting")
            self.work_dir.mkdir(parents=True, exist_ok=True)
            kwargs = {
                "on_log": self._log,
                "on_residual": lambda it, res: self.residual.emit(int(it), dict(res)),
                "should_stop": lambda: self._stop,
                "on_progress": self.snapshot.emit,
            }
            if self.case_dir is not None:
                kwargs["case_dir"] = self.case_dir
            if self.resume:
                kwargs["resume"] = True
            out.resumed = self.resume
            out.result = self.run_fn(self.case, self.work_dir, **kwargs)
            out.stopped = self._stop
            out.errors.extend(getattr(out.result, "errors", []) or [])
        except Exception as exc:  # noqa: BLE001 - reported to the user
            self._error(out, "Simulation", exc)
        if out.result is not None and getattr(out.result, "success", False):
            case_dir = Path(out.result.case_dir)
            self.stage.emit("Post-processing")
            if not self.in_thread_post:
                self._post_in_child(out, case_dir)
            else:
                try:
                    out.summary = self.summarize_fn(self.case, case_dir)
                except Exception as exc:  # noqa: BLE001
                    self._error(out, "Result summary", exc)
                try:
                    out.regions = self.load_regions_fn(case_dir) or {}
                except Exception as exc:  # noqa: BLE001
                    self._error(out, "Loading result fields", exc)
        self.finished.emit(out)
