"""Results left in the runs folder: shown again when their project is opened.

Owned by: workstream "ui".

A ``.yaml`` project holds the model, not the results. The window runs each case in
``<dossier des calculs>/<case name>/`` and records it in the run history
(``history.sqlite``) only once the results reach the Résultats tab. When the
application crashed or froze before that (e.g. during the post-processing), the
results were on disk but the window never showed them again.

So when a project is opened, :func:`find_saved_run` looks at the case's run folder.
If it holds a run that ended (converged, finished, stopped, or "running" with no news
for a while: the window that ran it is gone), :class:`ResultsRestorer` reads it back
(in a child process, see :mod:`airconstruct.postproc`) and puts it in the project.
:func:`find_history_record` tells a run already recorded in the history (reopened:
no new row) from one the crash lost (recorded now, so it can be compared later).
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from ..case import Case

ENDED = ("converged", "finished", "stopped")
#: a run folder still marked "running" whose state has not changed for this long was
#: left by a window that crashed or was killed (the solver writes it every iteration)
STALE_RUNNING = timedelta(minutes=2)


@dataclass
class SavedRun:
    case_dir: Path
    case: Case  # the case the run computed (case.yaml of the folder)
    status: str  # converged | finished | stopped (an interrupted run counts as stopped)
    iterations: int
    wall_time_s: float
    updated_at: datetime | None
    interrupted: bool  # the window ended during the run or its post-processing


def _when(s) -> datetime | None:
    try:
        return datetime.fromisoformat(s).astimezone()
    except (TypeError, ValueError):
        return None


def _has_results(case_dir: Path) -> bool:
    for root in (case_dir, case_dir / "processor0"):
        if not root.is_dir():
            continue
        for d in root.iterdir():
            try:
                t = float(d.name)
            except ValueError:
                continue
            if d.is_dir() and t > 0:
                return True
    return False


def find_saved_run(case_name: str, work_dir: Path, now: datetime | None = None
                   ) -> SavedRun | None:
    """The run of ``case_name`` left in ``work_dir`` with results to show, or None."""
    from ..runner import read_state

    case_dir = Path(work_dir) / case_name
    if not (case_dir / "case.yaml").is_file() or not _has_results(case_dir):
        return None
    state = read_state(case_dir)
    status = state.get("status")
    updated = _when(state.get("updated_at"))
    now = now or datetime.now().astimezone()
    interrupted = False
    if status == "running":
        if updated is None or now - updated < STALE_RUNNING:
            return None  # maybe still going on (another window, a solver still running)
        status, interrupted = "stopped", True
    if status not in ENDED:
        return None
    try:
        case = Case.load(case_dir / "case.yaml")
    except Exception:  # noqa: BLE001 - not readable by this version
        return None
    return SavedRun(case_dir, case, status, int(state.get("iteration") or 0),
                    float(state.get("wall_time_s") or 0.0), updated, interrupted)


def find_history_record(store, saved: SavedRun):
    """The history row of this run (same folder, recorded after its last state
    update), or None when the run was never recorded."""
    if store is None:
        return None
    try:
        rows = store.list(name=saved.case.name)
    except Exception:  # noqa: BLE001
        return None
    for r in rows:  # newest first
        if not r.case_dir or Path(r.case_dir) != saved.case_dir:
            continue
        ended = _when(r.ended_at)
        if saved.updated_at is None or (ended is not None and ended >= saved.updated_at):
            return r
        return None  # the newest row of the folder is older than the run: not recorded
    return None


def outcome_of(saved: SavedRun, summary, regions: dict, errors: list[str],
               store_id: str | None, post=None):
    """A worker.RunOutcome for a run read back from its folder."""
    from ..runner import RunResult
    from .worker import RunOutcome

    result = RunResult(case_dir=saved.case_dir, success=True,
                       converged=saved.status == "converged", iterations=saved.iterations,
                       wall_time_s=saved.wall_time_s, errors=list(errors))
    out = RunOutcome(result=result, summary=summary, regions=dict(regions),
                     errors=list(errors), stopped=saved.status == "stopped", post=post)
    out.store_id = store_id
    return out


class ResultsRestorer:
    """Reads a saved run back without blocking the window: the child process is
    waited for in a worker thread (no VTK there), the grids are loaded in the GUI
    thread by :meth:`poll` (driven by a QTimer of the window)."""

    def __init__(self, saved: SavedRun, postprocess_fn=None) -> None:
        from ..postproc import run_in_child

        self.saved = saved
        self._abort = False
        fn = postprocess_fn or run_in_child
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="restore")
        self.future: Future = self._pool.submit(fn, saved.case, saved.case_dir,
                                                lambda: self._abort)
        self._pool.shutdown(wait=False)

    def done(self) -> bool:
        return self.future.done()

    def cancel(self) -> None:
        self._abort = True

    def result(self):
        """(PostResult or None, error message or None); call once done()."""
        try:
            return self.future.result(), None
        except Exception as exc:  # noqa: BLE001
            return None, str(exc)
