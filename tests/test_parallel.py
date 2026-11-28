"""Parallel runs (decomposePar / mpirun / reconstructPar) with fake backends."""

import re
from pathlib import Path

import pytest
from test_case import EXAMPLE
from test_runner_phases import ITERATION

from airconstruct.case import Case
from airconstruct.foam.writer import _decompose, split_counts, write_case_setup
from airconstruct.runner import (
    MIN_CELLS_PER_CORE,
    Backend,
    ParallelPlan,
    decomposed_state,
    parse_cpu_info,
    resolve_cores,
    run_case,
)

# ------------------------------------------------------------------ decomposition


def test_split_counts_cut_the_fewest_faces():
    assert split_counts(1, (50, 30, 20)) == (1, 1, 1)
    assert split_counts(4, (73, 46, 31)) == (2, 2, 1)
    assert split_counts(8, (73, 46, 31)) == (4, 2, 1)
    assert split_counts(2, (10, 100, 10)) == (1, 2, 1)  # split the long axis
    assert split_counts(7, (100, 20, 20)) == (7, 1, 1)  # a prime: one direction
    # never more slabs than cells along an axis when it can be avoided
    px, py, pz = split_counts(16, (40, 40, 2))
    assert px * py * pz == 16 and pz <= 2


def test_decompose_dict_needs_no_scotch():
    d = _decompose(6, (60, 30, 10))
    assert d["numberOfSubdomains"] == 6 and d["method"] == "hierarchical"
    assert d["coeffs"]["n"] == "(3 2 1)" and d["hierarchicalCoeffs"] == d["coeffs"]
    assert _decompose(1)["numberOfSubdomains"] == 1


def test_every_region_gets_a_decompose_dict(tmp_path):
    case = Case.load(EXAMPLE)
    write_case_setup(case, tmp_path, cores=4)
    for region in [case.fluid_region, *case.solid_regions]:
        txt = (tmp_path / "system" / region / "decomposeParDict").read_text()
        assert re.search(r"numberOfSubdomains\s+4;", txt)
        assert "hierarchical" in txt
    assert '#includeIfPresent "stopRequest"' in (tmp_path / "system/controlDict").read_text()


# ------------------------------------------------------------------ core count


def test_parse_cpu_info_counts_physical_cores():
    ht = "# Core,Socket\n0,0\n0,0\n1,0\n1,0\n2,0\n2,0\n3,0\n3,0\nnproc=8\n"
    assert parse_cpu_info(ht) == 4
    assert parse_cpu_info("# lscpu missing\nnproc=6\n") == 6
    assert parse_cpu_info("") == 1
    # a taskset/cgroup limit below the physical cores wins
    assert parse_cpu_info("0,0\n1,0\n2,0\n3,0\nnproc=2\n") == 2


class _Cpus(Backend):
    def __init__(self, n):
        self.n = n

    def cpu_count(self):
        return self.n


def test_resolve_cores():
    case = Case.load(EXAMPLE)
    case.solver.cores = 3
    assert resolve_cores(case, _Cpus(16), n_cells=10) == 3  # explicit wins
    case.solver.cores = 0
    assert resolve_cores(case, _Cpus(8), n_cells=260_000) == 8
    assert resolve_cores(case, _Cpus(8), n_cells=4 * MIN_CELLS_PER_CORE) == 4
    assert resolve_cores(case, _Cpus(8), n_cells=100) == 1


def test_auto_is_the_default():
    from airconstruct.case import Solver

    assert Solver().cores == 0
    with pytest.raises(ValueError):
        Solver(cores=-1)


def test_parallel_plan_commands():
    plan = ParallelPlan(4)
    assert plan.solve("chtMultiRegionSimpleFoam") == [
        "mpirun", "--oversubscribe", "-np", "4", "chtMultiRegionSimpleFoam", "-parallel"]
    assert plan.decompose() == ["decomposePar", "-allRegions", "-force"]
    assert plan.decompose(latest_time=True)[-1] == "-latestTime"
    assert plan.reconstruct() == ["reconstructPar", "-allRegions", "-latestTime"]
    assert ParallelPlan(1).solve("app") == ["app"]
    custom = ParallelPlan(8, launcher=["mpirun", "--hostfile", "hosts"])
    assert custom.solve("app")[:3] == ["mpirun", "--hostfile", "hosts"]


# ------------------------------------------------------------------ run_case


class FakeParallel(Backend):
    """decomposePar makes processor* dirs; the solver iterates until the stop file of
    its system/stopRequest appears, writes the latest time in every processor dir and
    prints End; reconstructPar copies it to the case. ``crash_at``: the solver fails at
    that iteration (after writing it)."""

    def __init__(self, crash_at: int | None = None):
        self.commands: list[list[str]] = []
        self.signals = 0
        self.touched: list[str] = []
        self.it = 0
        self.crash_at = crash_at
        self.cwd: Path | None = None

    def available(self):
        return True, "fake"

    def cpu_count(self):
        return 4

    def write_now(self):
        self.signals += 1

    def touch(self, cwd, name):
        self.touched.append(name)
        super().touch(cwd, name)

    def run(self, argv, cwd, on_line=None):
        self.commands.append(list(argv))
        cwd = Path(cwd)
        if argv[0] == "decomposePar":
            n = int(re.search(r"numberOfSubdomains\s+(\d+);",
                              (cwd / "system/decomposeParDict").read_text()).group(1))
            for d in cwd.glob("processor*"):
                import shutil

                shutil.rmtree(d)
            for i in range(n):
                (cwd / f"processor{i}" / "0").mkdir(parents=True)
                (cwd / f"processor{i}" / "0" / "T").write_text("0")
            return 0
        if argv[0] == "reconstructPar":
            latest = decomposed_state(cwd)[1]
            (cwd / f"{latest:g}").mkdir(exist_ok=True)
            (cwd / f"{latest:g}" / "T").write_text("reconstructed")
            return 0
        if "chtMultiRegionSimpleFoam" not in argv:
            if argv[0] == "splitMeshRegions":
                (cwd / "constant" / "air" / "polyMesh").mkdir(parents=True, exist_ok=True)
            return 0
        assert argv[0] == "mpirun"
        stop = re.search(r'file\s+"\$FOAM_CASE/(\w+)"',
                         (cwd / "system/stopRequest").read_text()).group(1)
        while not (cwd / stop).exists():
            self.it += 1
            for line in ITERATION.format(i=self.it).splitlines():
                on_line(line)
            if self.crash_at is not None and self.it >= self.crash_at:
                self._write(cwd)
                on_line("--> FOAM FATAL ERROR: boom")
                return 1
        self._write(cwd)
        on_line("End")
        return 0

    def _write(self, cwd):
        for p in cwd.glob("processor*"):
            (p / str(self.it)).mkdir(exist_ok=True)
            (p / str(self.it) / "T").write_text(str(self.it))


def _case(cores=2, iterations=300):
    case = Case.load(EXAMPLE)
    case.solver.cores = cores
    case.solver.iterations = iterations
    return case


def _names(backend):
    return [c[0] for c in backend.commands]


def test_parallel_run_decomposes_stops_by_file_and_reconstructs(tmp_path):
    backend = FakeParallel()
    res = run_case(_case(cores=2), tmp_path, backend)
    assert res.success, res.errors
    names = _names(backend)
    assert names.count("decomposePar") == 1 and names[-1] == "reconstructPar"
    assert names.index("decomposePar") < names.index("mpirun")
    solves = [c for c in backend.commands if c[0] == "mpirun"]
    assert all(c[c.index("-np") + 1] == "2" for c in solves)
    # every phase ended through its own stop file, never with a signal
    assert backend.signals == 0 and len(backend.touched) == len(solves) >= 2
    assert len(set(backend.touched)) == len(backend.touched)
    case_dir = tmp_path / "electronics_box"
    assert (case_dir / str(backend.it) / "T").read_text() == "reconstructed"
    assert (case_dir / "processor1").is_dir()


def test_auto_cores_follow_the_backend(tmp_path):
    case = _case(cores=0)
    case.precision.level = 5  # ~240k cells: enough for every core
    backend = FakeParallel()
    res = run_case(case, tmp_path, backend)
    assert res.success, res.errors
    solve = next(c for c in backend.commands if c[0] == "mpirun")
    assert solve[solve.index("-np") + 1] == "4"


def test_failed_parallel_run_still_gathers_its_results(tmp_path):
    backend = FakeParallel(crash_at=120)
    res = run_case(_case(cores=2), tmp_path, backend)
    assert not res.success
    assert _names(backend)[-1] == "reconstructPar"
    assert (tmp_path / "electronics_box" / "120" / "T").read_text() == "reconstructed"


def test_resume_keeps_newer_decomposed_iterations(tmp_path):
    case_dir = tmp_path / "electronics_box"
    first = FakeParallel(crash_at=150)
    run_case(_case(cores=2, iterations=400), tmp_path, first)
    # as if the window had been closed before reconstructPar: newest only in processor*
    import shutil

    shutil.rmtree(case_dir / "150")
    assert decomposed_state(case_dir) == (2, 150.0, 0.0)

    again = FakeParallel()
    again.it = 150
    res = run_case(_case(cores=2, iterations=400), tmp_path, again, resume=True)
    assert res.success, res.errors
    assert "decomposePar" not in _names(again)  # the processor dirs are reused as they are
    assert again.commands[0][0] == "mpirun"


def test_resume_on_other_core_count_reconstructs_first(tmp_path):
    case_dir = tmp_path / "electronics_box"
    run_case(_case(cores=2, iterations=400), tmp_path, FakeParallel(crash_at=150))
    import shutil

    shutil.rmtree(case_dir / "150")
    again = FakeParallel()
    again.it = 150
    res = run_case(_case(cores=4, iterations=400), tmp_path, again, resume=True)
    assert res.success, res.errors
    names = _names(again)
    assert names[:3] == ["reconstructPar", "decomposePar", "mpirun"]
    assert "-latestTime" in again.commands[1]
    assert decomposed_state(case_dir)[0] == 4


def test_serial_run_never_decomposes(tmp_path):
    from test_runner_phases import FakeSolver

    backend = FakeSolver()
    res = run_case(_case(cores=1), tmp_path, backend)
    assert res.success
    assert backend.signals >= 2  # serial phases still end with the signal
    assert "airconstructStop" not in (tmp_path / "electronics_box/system/stopRequest").read_text()
