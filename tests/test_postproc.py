"""Post-processing in a child process, single read of the mesh, batched run log and
results found again in the run folder (the window froze, then lost them)."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip("pyvista")

from foam_fixture import write_case

from airconstruct import postproc, results
from airconstruct.case import Case

EXAMPLE = Path(__file__).parent / "data" / "results_box.yaml"
DIVISIONS = (40, 24, 30)
L = 0.2


def _T(x, region):
    if region == "air":
        return 298.15 + 10.0 * x[:, 0] / L
    return np.full(len(x), {"board": 310.0, "cpu": 350.0, "regulator": 330.0,
                            "ram": 320.0}[region])


def _U(x):
    u = np.zeros_like(x)
    u[:, 0] = 1.0
    return u


def _p(x):
    return 101325.0 + 10.0 * (1.0 - x[:, 0] / L)


@pytest.fixture(scope="module")
def case():
    c = Case.load(EXAMPLE)
    c.components[0].box.origin.z = 0.004
    for comp in c.components[1:]:
        comp.box.origin.z = 0.006
    return c


@pytest.fixture(scope="module")
def case_dir(case, tmp_path_factory):
    d = tmp_path_factory.mktemp("post") / case.name
    write_case(case, d, DIVISIONS, T=_T, U=_U, p=_p, times=("0", "100"))
    return d


def _same_summary(a, b):
    assert a.time == b.time
    assert a.air_t_max_c == pytest.approx(b.air_t_max_c)
    assert a.pressure_drop_pa == pytest.approx(b.pressure_drop_pa)
    assert [c.t_max_c for c in a.components] == pytest.approx([c.t_max_c for c in b.components])


def test_summarize_and_load_reads_the_mesh_once(case, case_dir, monkeypatch):
    calls = []
    real = results._read_blocks
    monkeypatch.setattr(results, "_read_blocks", lambda *a, **k: calls.append(1) or real(*a, **k))
    summary, regions = results.summarize_and_load(case, case_dir)
    assert len(calls) == 1
    _same_summary(summary, results.summarize(case, case_dir))
    assert set(regions) == {"air", *(c.name for c in case.components)}


def test_child_process_post_processing(case, case_dir):
    post = postproc.run_in_child(case, case_dir)
    try:
        assert post.summary_error is None and post.regions_error is None
        _same_summary(post.summary, results.summarize(case, case_dir))
        expected = results.load_regions(case_dir)
        assert set(post.region_files) == set(expected)
        grids = postproc.load_region_files(post)
    finally:
        postproc.cleanup(post)
    assert not post.out_dir.exists()  # the temporary files are removed
    for name, grid in expected.items():
        assert grids[name].n_cells == grid.n_cells
        assert np.allclose(grids[name].cell_data["T"], grid.cell_data["T"])


def test_child_process_reports_errors(case, tmp_path):
    (tmp_path / "constant").mkdir()  # an OpenFOAM case without results
    post = postproc.run_in_child(case, tmp_path)
    try:
        assert post.summary is None
        assert post.summary_error  # the reason, for the run log
        assert post.regions_error and not post.region_files
    finally:
        postproc.cleanup(post)


def test_child_process_can_be_aborted(case, case_dir):
    with pytest.raises(RuntimeError, match="interrupted"):
        postproc.run_in_child(case, case_dir, should_abort=lambda: True)


# ---------------------------------------------------------------------- worker / window
def test_worker_post_processes_in_a_child(qapp, case, case_dir, tmp_path):
    from airconstruct.runner import RunResult
    from airconstruct.ui.worker import RunWorker

    def run(c, work_dir, on_log=None, **_kw):
        on_log("solver done")
        return RunResult(case_dir, True, True, 100, 1.0)

    w = RunWorker(case, tmp_path, run_fn=run)
    got = []
    w.finished.connect(got.append)
    w.run()  # this thread: what matters is that it reads nothing itself
    out = got[0]
    assert out.summary is not None and out.regions == {} and out.post is not None
    assert w.take_log() == ["solver done"]
    assert out.load_fields() == []
    assert set(out.regions) == {"air", *(c.name for c in case.components)}
    assert out.post is None


def test_log_lines_are_batched(qapp, tmp_path, settings):
    from ui_support import fake_summary, make_window, run_and_wait

    from airconstruct.runner import RunResult

    n = 30000

    def run(case, work_dir, on_log=None, on_residual=None, case_dir=None, **_kw):
        on_log("$ blockMesh")
        on_log("--- phase flow: iterations 0..400")
        for i in range(n):
            on_log(f"line {i}")
            if i % 10000 == 9999:
                on_residual(i // 10000 + 1, {"Ux": 1e-3})
        d = Path(work_dir) / case.name
        d.mkdir(parents=True, exist_ok=True)
        return RunResult(d, True, True, 3, 1.0)

    win = make_window(tmp_path, settings, run_fn=run,
                      summarize_fn=fake_summary,
                      load_regions_fn=lambda d: {})
    signals = []
    win.runner.log.connect(signals.append)
    run_and_wait(qapp, win, timeout=60)
    r = win.runner
    from airconstruct.ui.run import LOG_KEEP

    assert r.log_lines[-1] == f"line {n - 1}"
    assert len(r.log_lines) <= LOG_KEEP * 1.5  # the whole log is in the run folder
    assert len(signals) < 50  # one widget update per batch, not 30 000
    shown = "\n".join(signals).split("\n")
    assert shown[:2] == ["$ blockMesh", "--- phase flow: iterations 0..400"]
    assert len(shown) == n + 2 and shown[-1] == f"line {n - 1}"  # all of them, in order
    assert [p.phase for p in r.history] == ["flow"] * 3  # the phase line came first
    win.close()


# ---------------------------------------------------------------------- saved results
def _run_folder(case, work_dir, case_dir, status, updated):
    d = Path(work_dir) / case.name
    if not d.exists():
        import shutil

        shutil.copytree(case_dir, d)
    case.save(d / "case.yaml")
    (d / "run.json").write_text(json.dumps({"status": status, "iteration": 100,
                                            "wall_time_s": 12.0,
                                            "updated_at": updated.isoformat()}))
    return d


def test_find_saved_run(case, case_dir, tmp_path):
    from airconstruct.ui import recovery

    now = datetime.now().astimezone()
    assert recovery.find_saved_run(case.name, tmp_path) is None
    _run_folder(case, tmp_path, case_dir, "converged", now)
    s = recovery.find_saved_run(case.name, tmp_path)
    assert s.status == "converged" and not s.interrupted and s.iterations == 100
    _run_folder(case, tmp_path, case_dir, "running", now)  # maybe still going on
    assert recovery.find_saved_run(case.name, tmp_path) is None
    _run_folder(case, tmp_path, case_dir, "running", now - timedelta(minutes=10))
    s = recovery.find_saved_run(case.name, tmp_path)
    assert s.status == "stopped" and s.interrupted
    _run_folder(case, tmp_path, case_dir, "failed", now)
    assert recovery.find_saved_run(case.name, tmp_path) is None


def test_opening_a_project_restores_its_results_once(qapp, case, case_dir, tmp_path, settings):
    """The window froze before the results were shown: they were on disk, not in the
    history. Opening the project shows them and records them, once."""
    from ui_support import make_window, wait_until

    from airconstruct.runs import RunStore

    work = tmp_path / "runs"
    run_dir = _run_folder(case, work, case_dir, "converged",
                          datetime.now().astimezone() - timedelta(minutes=1))
    project = tmp_path / "projet.yaml"
    case.save(project)

    win = make_window(tmp_path, settings, work_dir=work)
    assert win.load_case(project)
    assert wait_until(qapp, lambda: win.project.results is not None, 60)
    out = win.project.results.outcome
    assert out.summary is not None and out.success and not out.stopped
    assert set(out.regions) == {"air", *(c.name for c in case.components)}
    assert Path(out.result.case_dir) == run_dir
    assert not win.project.stale
    qapp.processEvents()
    rows = RunStore(work).list(name=case.name)
    assert len(rows) == 1 and Path(rows[0].case_dir) == run_dir

    # opened again: shown again, not recorded a second time
    win.project.clear_results()
    assert win.load_case(project)
    assert wait_until(qapp, lambda: win.project.results is not None, 60)
    assert win.project.results.outcome.store_id == rows[0].id
    qapp.processEvents()
    assert len(RunStore(work).list(name=case.name)) == 1
    win.close()


def test_interrupted_run_is_restored_as_resumable(qapp, case, case_dir, tmp_path, settings):
    from ui_support import make_window, wait_until

    work = tmp_path / "runs"
    _run_folder(case, work, case_dir, "running",
                datetime.now().astimezone() - timedelta(hours=1))
    project = tmp_path / "projet.yaml"
    case.save(project)
    win = make_window(tmp_path, settings, work_dir=work)
    win.runner.resume_problem_fn = lambda c, d: None
    assert win.load_case(project)
    assert wait_until(qapp, lambda: win.project.results is not None, 60)
    assert win.project.results.outcome.stopped
    assert win.runner.can_resume() == (True, "")
    assert "interrompu" in win.status.currentMessage()
    win.close()
