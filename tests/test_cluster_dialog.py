"""The "Autres ordinateurs" dialog (Simulation step): add, test and save machines."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from ui_support import make_window, wait_until

from airconstruct.cluster import ClusterConfig, Host, HostCheck, InstallResult, MasterInfo


def _dialog(tmp_path, checks=None, **kw):
    from airconstruct.ui.tabs.simulation.cluster_dialog import ClusterDialog

    calls = []

    def check(host, cfg):
        calls.append(host)
        return (checks or {}).get(host.address, HostCheck(True, f"{host.address} prête", {}, 8))

    dlg = ClusterDialog(path=tmp_path / "cluster.json", check_fn=check,
                        master_fn=lambda: MasterInfo("ssh-ed25519 AAAA me@pc", ["192.168.1.10"],
                                                     "mat"), **kw)
    return dlg, calls


def test_add_test_and_save(qapp, tmp_path):
    dlg, calls = _dialog(tmp_path, {"10.0.0.3": HostCheck(False, "SSH : connexion refusée")},
                         local_cores=4)
    assert wait_until(qapp, lambda: dlg.copy_auth_button.isEnabled())
    assert "192.168.1.10" in dlg.master_label.text()
    assert dlg.authorize_text().endswith(">> ~/.ssh/authorized_keys && chmod 600 "
                                         "~/.ssh/authorized_keys")
    dlg.add_host(Host(address="10.0.0.2", user="mat", port=2222, slots=6))
    dlg.add_host(Host(address="10.0.0.3", slots=2))
    dlg.enabled.setChecked(True)
    assert "4 cœurs ici + 8 cœurs sur 2 autres ordinateurs" in dlg.total.text()
    dlg.test_rows(range(2))
    assert wait_until(qapp, lambda: len(dlg.checks) == 2)
    assert [h.address for h in calls] == ["10.0.0.2", "10.0.0.3"]
    assert dlg.checks[0].ok and dlg.table.item(0, 6).text().startswith("✓")
    assert dlg.table.item(1, 6).text() == "✗ SSH : connexion refusée"
    assert dlg.save()
    cfg = ClusterConfig.load(tmp_path / "cluster.json")
    assert cfg.enabled and [h.address for h in cfg.hosts] == ["10.0.0.2", "10.0.0.3"]
    assert cfg.hosts[0] == Host(address="10.0.0.2", user="mat", port=2222, slots=6)


def test_invalid_entries_are_refused(qapp, tmp_path):
    dlg, calls = _dialog(tmp_path)
    r = dlg.add_host(Host(address="bad host", slots=2))
    dlg.enabled.setChecked(True)
    dlg.test_rows([r])
    assert not calls and "adresse invalide" in dlg.table.item(r, 6).text()
    assert not dlg.save()
    assert dlg.error.isVisibleTo(dlg) and "adresse invalide" in dlg.error.text()
    dlg.table.selectRow(r)
    dlg.remove_selected()
    assert dlg.table.rowCount() == 0
    assert not dlg.save()  # enabled with no machine
    dlg.enabled.setChecked(False)
    assert dlg.save()
    assert not ClusterConfig.load(tmp_path / "cluster.json").enabled


def test_editing_a_row_resets_its_test(qapp, tmp_path):
    dlg, _ = _dialog(tmp_path)
    r = dlg.add_host(Host(address="10.0.0.2", slots=2))
    dlg.test_rows([r])
    assert wait_until(qapp, lambda: r in dlg.checks)
    dlg.table.item(r, 5).setText("3")
    assert r not in dlg.checks and dlg.table.item(r, 6).text() == "non testé"
    assert dlg.host(r).slots == 3


def test_loads_saved_machines(qapp, tmp_path):
    ClusterConfig(enabled=True, hosts=[Host(address="pc2", slots=4, label="Salon",
                                            foam_bashrc="/opt/of/etc/bashrc")]).save(
        tmp_path / "cluster.json")
    dlg, _ = _dialog(tmp_path)
    assert dlg.enabled.isChecked() and dlg.table.rowCount() == 1
    assert dlg.host(0) == Host(address="pc2", slots=4, label="Salon",
                               foam_bashrc="/opt/of/etc/bashrc")


def test_solver_card_button_and_summary(qapp, tmp_path, settings, monkeypatch):
    from airconstruct.ui.tabs.simulation.cluster_dialog import summary

    path = tmp_path / "cluster.json"
    monkeypatch.setenv("AIRCONSTRUCT_CLUSTER_CONFIG", str(path))
    win = make_window(tmp_path, settings)
    card = win.tabs["simulation"].solver_card
    assert card.cluster_label.text() == "Cet ordinateur seul"
    cfg = ClusterConfig(enabled=True, hosts=[Host(address="pc2", slots=4, label="Salon")])
    assert summary(cfg) == "+ 1 ordinateur (4 cœurs) : Salon"
    cfg.save(path)
    card.refresh_cluster()
    assert card.cluster_label.text() == "+ 1 ordinateur (4 cœurs) : Salon"
    monkeypatch.setattr("airconstruct.ui.tabs.simulation.cluster_dialog.master_info",
                        lambda: MasterInfo(error="pas de WSL"))
    dlg = card.open_cluster()
    assert dlg.table.rowCount() == 1
    assert wait_until(qapp, lambda: "pas de WSL" in dlg.master_label.text())
    dlg.reject()


def test_install_openfoam_on_a_machine_without_it(qapp, tmp_path):
    missing = HostCheck(False, "pc2 : OpenFOAM (chtMultiRegionSimpleFoam) introuvable",
                        {"local_version": "v2312"}, 8, installable=True)
    results = {"10.0.0.2": missing}
    installs, asked = [], []

    def install(host, password, version, on_line=None, on_progress=None):
        installs.append((host.address, password, version))
        on_line("== airconstruct: step 4/4 openfoam2312-default")
        on_progress(0.35)
        results["10.0.0.2"] = HostCheck(True, "pc2 prête", {}, 8)
        return InstallResult(True, "OpenFOAM installé", "/usr/lib/openfoam/openfoam2312/etc/bashrc")

    from airconstruct.ui.tabs.simulation.cluster_dialog import ClusterDialog

    dlg = ClusterDialog(path=tmp_path / "c.json", check_fn=lambda h, c: results[h.address],
                        master_fn=lambda: MasterInfo(error="x"), install_fn=install,
                        ask_password=lambda h, v: asked.append(v) or "pw")
    r = dlg.add_host(Host(address="10.0.0.2", slots=4))
    assert not dlg.install_button.isEnabled()
    dlg.test_rows([r])
    assert wait_until(qapp, lambda: r in dlg.checks)
    assert "Installer OpenFOAM" in dlg.table.item(r, 6).text()
    dlg.table.selectRow(r)
    assert dlg.install_button.isEnabled()
    dlg.install_button.click()
    assert wait_until(qapp, lambda: r in dlg.checks and dlg.checks[r].ok)
    assert asked == ["v2312"] and installs == [("10.0.0.2", "pw", "v2312")]
    assert dlg.host(r).foam_bashrc == "/usr/lib/openfoam/openfoam2312/etc/bashrc"
    assert dlg.log.isVisibleTo(dlg)
    log = dlg.log.toPlainText()
    assert "Installation d'OpenFOAM v2312" in log and "step 4/4 openfoam2312-default" in log
    assert "✓ OpenFOAM installé" in log
    assert not dlg.install_button.isEnabled()


def test_install_cancelled_or_failed(qapp, tmp_path):
    from airconstruct.ui.tabs.simulation.cluster_dialog import ClusterDialog

    answers = [None, "pw"]
    dlg = ClusterDialog(
        path=tmp_path / "c.json",
        check_fn=lambda h, c: HostCheck(False, "introuvable", {}, 8, installable=True),
        master_fn=lambda: MasterInfo(error="x"),
        install_fn=lambda *a, **k: InstallResult(False, "Installation d'OpenFOAM : mot de passe "
                                                 "sudo refusé"),
        ask_password=lambda h, v: answers.pop(0))
    r = dlg.add_host(Host(address="10.0.0.2", slots=4))
    dlg.test_rows([r])
    assert wait_until(qapp, lambda: r in dlg.checks)
    assert not dlg.install_row(r)  # cancelled: nothing happens
    assert dlg.install_row(r)
    assert wait_until(qapp, lambda: "mot de passe sudo refusé" in dlg.table.item(r, 6).text())
    # the whole message, also outside the (cut) État cell, and in the log
    assert dlg.detail.isVisibleTo(dlg) and "mot de passe sudo refusé" in dlg.detail.text()
    assert "✗ Installation d'OpenFOAM : mot de passe sudo refusé" in dlg.log.toPlainText()
