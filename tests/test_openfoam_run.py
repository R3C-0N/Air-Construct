"""End-to-end run of the example case. Needs OpenFOAM: pytest -m openfoam."""

import os
from pathlib import Path

import pytest
from test_case import EXAMPLE

from airconstruct.case import Case
from airconstruct.runner import LocalBackend, run_case

RUNS = Path(__file__).parent.parent / "runs"


@pytest.mark.openfoam
def test_example_converges():
    backend = LocalBackend()
    ok, msg = backend.available()
    if not ok:
        if os.environ.get("AIRCONSTRUCT_REQUIRE_OPENFOAM"):
            pytest.fail(msg)
        pytest.skip(msg)
    case = Case.load(EXAMPLE)
    case.precision.level = 1
    res = run_case(case, RUNS, backend)
    assert res.success, "\n".join(res.errors)
    assert res.converged
    t = {r: tmax for r, (_, tmax) in res.region_temperatures.items()}
    # every powered part is hotter than the air inlet, the CPU is hotter than its heatsink
    assert all(t[c.name] > case.ambient_temperature for c in case.components if c.power > 0)
    assert t["cpu"] >= t["heatsink"]


@pytest.mark.openfoam
def test_example_converges_in_parallel():
    """decomposePar + mpirun + reconstructPar; phases end through the stop file."""
    backend = LocalBackend()
    ok, msg = backend.available()
    if not ok:
        if os.environ.get("AIRCONSTRUCT_REQUIRE_OPENFOAM"):
            pytest.fail(msg)
        pytest.skip(msg)
    case = Case.load(EXAMPLE)
    case.precision.level = 1
    case.solver.cores = 2
    case.name = "electronics_box_parallel"
    lines: list[str] = []
    res = run_case(case, RUNS, backend, on_log=lines.append)
    assert res.success, "\n".join(res.errors)
    assert res.converged
    assert not any("stopping it" in line for line in lines), "a phase did not end cleanly"
    latest = max(float(d.name) for d in res.case_dir.iterdir()
                 if d.is_dir() and d.name.replace(".", "").isdigit())
    assert latest == res.iterations  # the last iteration was gathered from processor*
    t = {r: tmax for r, (_, tmax) in res.region_temperatures.items()}
    assert t["cpu"] >= t["heatsink"]
