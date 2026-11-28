"""Post-processing of a finished run in a child process.

Owned by: workstream "results".

Reading an OpenFOAM case with VTK (``results._read_blocks``) takes seconds and gigabytes
on a real case (31 regions, 260 000 cells: ~9 s, ~7 GB of address space). Done in a
QThread of the window, it ran VTK at the same time as the 3D view rendered in the GUI
thread, and VTK is not thread safe: on Windows the window froze for good. So the window
never reads the case itself after a run: :func:`run_in_child` starts this module in a
child process (``python -c`` / the frozen app's ``-c``), which reads the mesh once,
computes the summary and writes

- ``summary.pkl``: the :class:`results.Summary` (plain data: unpickled without VTK),
- ``regions/NNN.vtu``: one grid per region (binary VTK XML, quick to read back),
- ``manifest.json``: {"summary_error", "regions_error", "regions": {name: file}}.

The caller loads the grids in the GUI thread (:func:`load_region_files`), the only
thread that touches VTK. The child's memory goes back to the system when it exits.
"""

from __future__ import annotations

import json
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .case import Case

MANIFEST = "manifest.json"
_CODE = "import sys; from airconstruct.postproc import main; sys.exit(main(sys.argv[1:]))"


@dataclass
class PostResult:
    """What the child computed (the grids stay on disk until loaded)."""

    out_dir: Path
    summary: object | None = None  # results.Summary
    summary_error: str | None = None
    region_files: dict[str, Path] = field(default_factory=dict)
    regions_error: str | None = None


def _error_text(exc: BaseException) -> str:
    return f"{exc}\n" + "".join(traceback.format_exception(exc)).rstrip()


def compute(case: Case, case_dir: Path, out_dir: Path) -> dict:
    """Read ``case_dir`` once, write the summary and the grids to ``out_dir``. Returns
    the manifest (also written to ``out_dir/manifest.json``)."""
    from . import results

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict = {"summary_error": None, "regions_error": None, "regions": {}}
    try:
        t, blocks = results._read_blocks(Path(case_dir))
    except Exception as exc:  # noqa: BLE001 - reported by the window
        manifest["summary_error"] = manifest["regions_error"] = _error_text(exc)
        blocks = None
    if blocks is not None:
        try:
            summary = results.summarize_blocks(case, Path(case_dir), t, blocks)
            with open(out_dir / "summary.pkl", "wb") as fh:
                pickle.dump(summary, fh)
        except Exception as exc:  # noqa: BLE001
            manifest["summary_error"] = _error_text(exc)
        try:
            reg_dir = out_dir / "regions"
            reg_dir.mkdir(exist_ok=True)
            for i, (name, grid) in enumerate(results.regions_of(blocks).items()):
                fname = f"{i:03d}.vtu"
                grid.save(str(reg_dir / fname), binary=True)
                manifest["regions"][name] = f"regions/{fname}"
        except Exception as exc:  # noqa: BLE001
            manifest["regions_error"] = _error_text(exc)
            manifest["regions"] = {}
    (out_dir / MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def main(argv: list[str]) -> int:
    """Child entry point: ``<case.json> <case_dir> <out_dir>``."""
    case_json, case_dir, out_dir = argv[:3]
    case = Case.model_validate_json(Path(case_json).read_text(encoding="utf-8"))
    compute(case, Path(case_dir), Path(out_dir))
    return 0


def _command(args: list[str]) -> list[str]:
    # the frozen app handles "-c CODE args" like python (packaging/launcher.py)
    return [sys.executable, "-c", _CODE, *args]


def read_manifest(out_dir: Path) -> PostResult:
    out_dir = Path(out_dir)
    m = json.loads((out_dir / MANIFEST).read_text(encoding="utf-8"))
    res = PostResult(out_dir, summary_error=m.get("summary_error"),
                     regions_error=m.get("regions_error"),
                     region_files={k: out_dir / v for k, v in m.get("regions", {}).items()})
    if res.summary_error is None:
        try:
            with open(out_dir / "summary.pkl", "rb") as fh:
                res.summary = pickle.load(fh)  # our own file, just written
        except Exception as exc:  # noqa: BLE001
            res.summary_error = _error_text(exc)
    return res


def run_in_child(case: Case, case_dir: Path, should_abort: Callable[[], bool] | None = None,
                 poll_s: float = 0.1) -> PostResult:
    """Post-process ``case_dir`` in a child process and wait for it (no VTK in this
    process). The grids are left in ``PostResult.out_dir``: call
    :func:`load_region_files` from the GUI thread, which also removes the directory.
    ``should_abort`` (polled) kills the child, e.g. when the window closes."""
    out_dir = Path(tempfile.mkdtemp(prefix="airconstruct-post-"))
    case_json = out_dir / "case.json"
    case_json.write_text(case.model_dump_json(), encoding="utf-8")
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    err_path = out_dir / "stderr.txt"
    try:
        with open(err_path, "wb") as err:
            proc = subprocess.Popen(_command([str(case_json), str(case_dir), str(out_dir)]),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=err, **kw)
            while proc.poll() is None:
                if should_abort is not None and should_abort():
                    proc.kill()
                    proc.wait()
                    raise RuntimeError("post-processing interrupted")
                time.sleep(poll_s)
        if not (out_dir / MANIFEST).is_file():
            tail = err_path.read_text(encoding="utf-8", errors="replace").strip()[-2000:]
            raise RuntimeError(f"the post-processing process ended with code "
                               f"{proc.returncode}" + (f":\n{tail}" if tail else ""))
        return read_manifest(out_dir)
    except BaseException:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise


def load_region_files(res: PostResult) -> dict:
    """Read the grids written by the child (call it from the GUI thread) and remove its
    directory. {region: pyvista.UnstructuredGrid}."""
    try:
        if not res.region_files:
            return {}
        import pyvista as pv

        return {name: pv.read(str(path)) for name, path in res.region_files.items()}
    finally:
        cleanup(res)


def cleanup(res: PostResult) -> None:
    if res.out_dir is not None and os.path.isdir(res.out_dir):
        shutil.rmtree(res.out_dir, ignore_errors=True)
