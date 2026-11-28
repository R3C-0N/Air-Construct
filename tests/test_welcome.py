"""The startup "Accueil" window: recent projects, ways to start, saved runs."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from ui_support import EXAMPLE, fake_summary, make_window

from airconstruct.case import Case
from airconstruct.runs import RunStore


def _store_run(root: Path, case: Case, case_dir: Path | None = None) -> str:
    store = RunStore(root)
    rec = store.add(case, label="interface", status="running")
    store.update(rec.id, status="converged", ended_at=rec.created_at, converged=True,
                 iterations=120, wall_time_s=90.0,
                 case_dir=str(case_dir or rec.case_dir),
                 summary=fake_summary(case, None).to_dict())
    return rec.id


@pytest.fixture
def win(qapp, tmp_path, settings):
    w = make_window(tmp_path, settings, summarize_fn=fake_summary,
                    load_regions_fn=lambda d: {})
    yield w
    w.close()


def test_short_date():
    from airconstruct.ui.welcome import short_date

    now = datetime(2026, 11, 28, 17, 0, tzinfo=timezone.utc)
    assert short_date(datetime(2026, 11, 28, 15, 12, tzinfo=timezone.utc), now) == "aujourd’hui, 15:12"
    assert short_date(datetime(2026, 11, 27, 18, 40, tzinfo=timezone.utc), now) == "hier, 18:40"
    assert short_date(datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc), now) == "2 nov."
    assert short_date(datetime(2025, 8, 2, 9, 0, tzinfo=timezone.utc), now) == "2 août 2025"


def test_recent_statuses(win, tmp_path):
    from airconstruct.ui.welcome import finished_runs, open_history, recent_entries

    case = Case.load(EXAMPLE)
    fresh = tmp_path / "a_jour.yaml"
    assert win.write_case(fresh)
    changed = case.model_copy(update={"name": "modifie"})
    other = tmp_path / "modifie.yaml"
    win.new_case(changed)
    assert win.write_case(other)
    never = case.model_copy(update={"name": "jamais"})
    win.new_case(never)
    assert win.write_case(tmp_path / "jamais.yaml")
    _store_run(win.work_dir, case)
    _store_run(win.work_dir, changed.model_copy(update={"ambient_temperature": 40.0}))
    runs = finished_runs(open_history(win.work_dir))
    entries = recent_entries([str(fresh), str(other), str(tmp_path / "jamais.yaml"),
                              str(tmp_path / "parti.yaml")], runs)
    assert [e.status for e in entries] == ["Résultats à jour", "Résultats périmés",
                                           "Pas encore calculé", "Introuvable"]
    assert entries[0].when.startswith("aujourd’hui")
    assert entries[3].missing


def test_no_history_folder_is_not_created(win, tmp_path):
    from airconstruct.ui.welcome import open_history

    assert open_history(tmp_path / "nulle_part") is None
    assert not (tmp_path / "nulle_part").exists()


def test_welcome_opens_a_recent_project(win, tmp_path):
    p = tmp_path / "projet.yaml"
    assert win.write_case(p)
    win.new_case({"name": "vide", "enclosure": {"x": 0.1, "y": 0.1, "z": 0.1}})
    dlg = win.show_welcome()
    assert dlg.recent_list.count() == 1 and dlg.open_button.isEnabled()
    assert dlg.open_selected()
    assert Path(win.project.path).resolve() == p.resolve()
    assert not dlg.isVisible()


def test_welcome_search_and_remove(win, tmp_path):
    for n in ("alpha", "beta"):
        win.new_case(Case.load(EXAMPLE).model_copy(update={"name": n}))
        assert win.write_case(tmp_path / f"{n}.yaml")
    dlg = win.show_welcome()
    dlg.search.setText("alp")
    hidden = [dlg.recent_list.item(i).isHidden() for i in range(dlg.recent_list.count())]
    assert hidden == [True, False]  # beta (newest first) hidden
    dlg.remove_recent(str((tmp_path / "beta.yaml").resolve()))
    assert [Path(f).name for f in win.recent_files()] == ["alpha.yaml"]
    assert dlg.recent_list.count() == 1
    dlg.reject()


def test_welcome_missing_file_cannot_be_opened(win, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    win.settings.setValue("recent_files", [str(tmp_path / "parti.yaml")])
    dlg = win.show_welcome()
    assert not dlg.open_button.isEnabled()
    dlg.recent_list.setCurrentRow(0)
    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    assert not dlg.open_selected()
    assert win.recent_files() == [] and dlg.recent_list.count() == 0
    dlg.reject()


def test_welcome_example_and_new_project(win):
    win.new_case({"name": "vide", "enclosure": {"x": 0.1, "y": 0.1, "z": 0.1}})
    dlg = win.show_welcome()
    assert dlg.open_example()
    assert win.project.path is None and win.project.data["components"]
    dlg = win.show_welcome()
    win.ask_new_project = lambda parent, example, recent: {"name": "neuf",
                                                           "enclosure": {"x": 1, "y": 1, "z": 1}}
    assert dlg.new_project()
    assert win.project.data["name"] == "neuf"
    dlg = win.show_welcome()
    win.ask_new_project = lambda *a: None  # cancelled: the welcome stays
    assert not dlg.new_project() and dlg.isVisible()
    dlg.reject()


def test_last_run_opens_project_and_results(win, tmp_path):
    case = Case.load(EXAMPLE)
    p = tmp_path / "calcule.yaml"
    assert win.write_case(p)
    case_dir = tmp_path / "runs" / case.name
    case_dir.mkdir(parents=True)
    _store_run(win.work_dir, case, case_dir)
    win.new_case({"name": "vide", "enclosure": {"x": 0.1, "y": 0.1, "z": 0.1}})
    dlg = win.show_welcome()
    assert dlg.last_run_button.isEnabled()
    assert dlg.open_last_run()
    assert Path(win.project.path).resolve() == p.resolve()
    res = win.project.results
    assert res is not None and res.outcome.success and not win.project.stale
    assert res.outcome.result.iterations == 120
    assert win.current_tab.key == "results"


def test_old_run_uses_saved_numbers(win, tmp_path):
    """A run whose folder a newer run reused: numbers from the history, no fields."""
    from airconstruct.ui.welcome import finished_runs, open_history

    case = Case.load(EXAMPLE)
    case_dir = tmp_path / "runs" / case.name
    case_dir.mkdir(parents=True)
    _store_run(win.work_dir, case, case_dir)
    _store_run(win.work_dir, case, case_dir)
    runs = finished_runs(open_history(win.work_dir))
    calls = []
    win.runner._summarize_fn = lambda c, d: calls.append(d) or fake_summary(c, d)
    assert win.open_run(runs[1], runs)
    assert calls == []  # older run: not read back from the shared folder
    assert win.project.path is None  # no recent file of that name: the case it ran on
    assert win.project.results.outcome.summary.components
    assert win.open_run(runs[0], runs)
    assert calls == [case_dir]


def test_history_dialog(win, qapp):
    from airconstruct.ui.welcome import RunHistoryDialog, finished_runs, open_history

    _store_run(win.work_dir, Case.load(EXAMPLE))
    runs = finished_runs(open_history(win.work_dir))
    dlg = RunHistoryDialog(runs, win)
    assert dlg.table.rowCount() == 1
    assert dlg.table.item(0, 2).text() == "convergé"
    assert dlg.table.item(0, 5).text().endswith("°C")
    dlg.open_selected()
    assert dlg.chosen is runs[0]


def test_welcome_without_runs(win):
    dlg = win.show_welcome()
    assert not dlg.last_run_button.isEnabled()
    dlg.reject()


def test_check_openfoam(win):
    dlg = win.show_welcome()
    dlg.check_backend = lambda: (True, "OpenFOAM v2406")
    assert dlg.check_openfoam()
    assert "prêt" in dlg.foam_label.text() and dlg.isVisible()
    offered = []
    win.offer_openfoam_setup = lambda: offered.append(1)
    dlg.check_backend = lambda: (False, "openfoam not found")
    assert not dlg.check_openfoam()
    assert offered == [1] and not dlg.isVisible()


def test_show_at_startup_setting(win):
    from airconstruct.ui.welcome import show_at_startup

    assert show_at_startup(win.settings)
    dlg = win.show_welcome()
    dlg.show_check.setChecked(False)
    assert not show_at_startup(win.settings)
    dlg.reject()


def test_quit_closes_the_window(win, qapp):
    from ui_support import wait_until

    win.show()
    dlg = win.show_welcome()
    dlg.quit_app()
    assert wait_until(qapp, lambda: not win.isVisible(), 2.0)
