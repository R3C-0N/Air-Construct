""""Autres ordinateurs" dialog of the Simulation step: the computers of the network that
lend their cores to the runs started here (see airconstruct/cluster.py).

Add, edit, remove and test machines, show this computer's SSH key with the command that
authorises it on a machine, and the setup guide. Saved to cluster.config_path() (a
per-computer setting, not part of the project). Tests run in background threads; the
check and key functions are injectable for the tests.

Owned by: workstream "cluster".
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ....cluster import (
    NODE_SETUP_GUIDE,
    ClusterConfig,
    Host,
    HostCheck,
    InstallResult,
    MasterInfo,
    authorize_command,
    check_host,
    install_openfoam,
    master_info,
    openfoam_package,
)
from ...theme import set_prop

COLUMNS = ["Actif", "Nom", "Adresse (IP)", "Utilisateur", "Port SSH", "Cœurs", "État"]
C_ON, C_LABEL, C_ADDR, C_USER, C_PORT, C_SLOTS, C_STATE = range(len(COLUMNS))

CheckFn = Callable[[Host, ClusterConfig], HostCheck]
MasterFn = Callable[[], MasterInfo]
#: install_openfoam(host, password, version, on_progress=...) -> InstallResult
InstallFn = Callable[..., InstallResult]
#: asks the sudo password of a node; None = cancelled
AskPasswordFn = Callable[[Host, str], "str | None"]


def summary(config: ClusterConfig) -> str:
    """One line for the Solver card: which other computers take part."""
    hosts = config.active_hosts()
    if not hosts:
        return "Cet ordinateur seul"
    cores = sum(h.slots for h in hosts)
    names = ", ".join(h.name for h in hosts[:3]) + ("…" if len(hosts) > 3 else "")
    return f"+ {len(hosts)} ordinateur{'s' if len(hosts) > 1 else ''} ({cores} cœurs) : {names}"


class _Relay(QObject):
    """Brings background results back to the GUI thread."""

    checked = Signal(int, object)  # row, HostCheck
    master = Signal(object)  # MasterInfo
    install_progress = Signal(int, float)  # row, fraction
    installed = Signal(int, object)  # row, InstallResult
    install_line = Signal(int, str)  # row, one line of the installation's output


class ClusterDialog(QDialog):
    saved = Signal(object)  # ClusterConfig

    def __init__(self, parent: QWidget | None = None, path: Path | None = None,
                 check_fn: CheckFn | None = None, master_fn: MasterFn | None = None,
                 local_cores: int | None = None, install_fn: InstallFn | None = None,
                 ask_password: AskPasswordFn | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Autres ordinateurs")
        self.setMinimumWidth(760)
        self.path = path
        self.config = ClusterConfig.load(path)
        self._check_fn: CheckFn = check_fn or (lambda h, c: check_host(h, config=c))
        self._master_fn: MasterFn = master_fn or master_info
        self._install_fn: InstallFn = install_fn or install_openfoam
        self._ask_password: AskPasswordFn = ask_password or self._password_prompt
        self.installing: set[int] = set()
        self.local_cores = local_cores
        self.master: MasterInfo | None = None
        self.checks: dict[int, HostCheck] = {}
        self._relay = _Relay(self)
        self._relay.checked.connect(self._on_checked)
        self._relay.master.connect(self._on_master)
        self._relay.install_progress.connect(self._on_install_progress)
        self._relay.installed.connect(self._on_installed)
        self._relay.install_line.connect(self._on_install_line)
        self._threads: list[threading.Thread] = []
        self._syncing = False

        lay = QVBoxLayout(self)
        title = QLabel("Répartir les calculs sur plusieurs ordinateurs")
        set_prop(title, role="title")
        title.setStyleSheet("font-size: 18px;")
        sub = QLabel("Les ordinateurs du réseau local ci-dessous prêtent leurs cœurs au calcul "
                     "lancé ici (OpenFOAM en parallèle avec MPI). Aucun dossier partagé n'est "
                     "nécessaire : le cas leur est copié automatiquement.")
        sub.setWordWrap(True)
        set_prop(sub, role="muted")
        lay.addWidget(title)
        lay.addWidget(sub)

        self.enabled = QCheckBox("Utiliser ces ordinateurs pour les prochains calculs")
        self.enabled.setChecked(self.config.enabled)
        self.enabled.toggled.connect(self._update_summary)
        lay.addWidget(self.enabled)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(C_STATE, QHeaderView.ResizeMode.Stretch)
        self.table.itemChanged.connect(self._on_item_changed)
        lay.addWidget(self.table, 1)

        row = QHBoxLayout()
        self.add_button = QPushButton("Ajouter un ordinateur")
        self.remove_button = QPushButton("Retirer")
        self.test_button = QPushButton("Tester la sélection")
        self.test_all_button = QPushButton("Tester tout")
        self.install_button = QPushButton("Installer OpenFOAM")
        self.install_button.setToolTip("Installer sur la machine sélectionnée la même version "
                                       "d'OpenFOAM que sur cet ordinateur (par SSH)")
        self.install_button.setEnabled(False)
        set_prop(self.remove_button, kind="flat")
        for b in (self.add_button, self.remove_button, self.test_button, self.test_all_button,
                  self.install_button):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        self.add_button.clicked.connect(lambda: self.add_host(Host(address="", slots=4)))
        self.remove_button.clicked.connect(self.remove_selected)
        self.test_button.clicked.connect(lambda: self.test_rows(self._selected_rows()))
        self.test_all_button.clicked.connect(lambda: self.test_rows(range(self.table.rowCount())))
        self.install_button.clicked.connect(self.install_selected)
        self.table.itemSelectionChanged.connect(self._update_install_button)

        # full text of the last error (the État cell cuts long messages)
        self.detail = QLabel()
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        set_prop(self.detail, role="pill", tone="danger")
        self.detail.setVisible(False)
        lay.addWidget(self.detail)
        # live output of the OpenFOAM installation on a machine (ssh, sudo, apt-get)
        self.log_label = QLabel("Journal de l'installation")
        set_prop(self.log_label, role="muted")
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setMinimumHeight(160)
        self.log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        for w in (self.log_label, self.log):
            w.setVisible(False)
            lay.addWidget(w)

        self.total = QLabel()
        set_prop(self.total, role="muted")
        lay.addWidget(self.total)

        # this computer
        me = QLabel("Cet ordinateur")
        set_prop(me, role="title")
        lay.addWidget(me)
        self.master_label = QLabel("Lecture de la clé SSH de cet ordinateur…")
        self.master_label.setWordWrap(True)
        set_prop(self.master_label, role="muted")
        lay.addWidget(self.master_label)
        key_row = QHBoxLayout()
        self.key_edit = QLineEdit()
        self.key_edit.setReadOnly(True)
        self.key_edit.setPlaceholderText("clé publique SSH")
        self.copy_auth_button = QPushButton("Copier « Autoriser cet ordinateur »")
        self.copy_auth_button.setToolTip("Commande à coller dans le terminal Linux / Ubuntu de "
                                         "chaque machine distante")
        self.copy_auth_button.setEnabled(False)
        self.copy_auth_button.clicked.connect(self.copy_authorize)
        key_row.addWidget(self.key_edit, 1)
        key_row.addWidget(self.copy_auth_button)
        lay.addLayout(key_row)

        # advanced
        adv = QFormLayout()
        self.network = QLineEdit(self.config.network)
        self.network.setPlaceholderText("automatique (exemple : 192.168.1.0/24)")
        self.port_min = QSpinBox()
        self.port_min.setRange(1024, 65335)
        self.port_min.setValue(self.config.port_min)
        self.port_min.setToolTip("MPI utilise ce port et les 199 suivants : ouvrez-les dans "
                                 "le pare-feu de chaque machine")
        adv.addRow("Réseau utilisé par MPI", self.network)
        adv.addRow("Premier port MPI", self.port_min)
        lay.addLayout(adv)

        self.guide_button = QPushButton("Comment préparer une machine ?")
        set_prop(self.guide_button, kind="flat")
        self.guide = QPlainTextEdit(NODE_SETUP_GUIDE)
        self.guide.setReadOnly(True)
        self.guide.setMinimumHeight(220)
        self.guide.setVisible(False)
        self.guide_button.clicked.connect(lambda: self.guide.setVisible(not self.guide.isVisible()))
        lay.addWidget(self.guide_button, 0, Qt.AlignmentFlag.AlignLeft)
        lay.addWidget(self.guide)

        self.error = QLabel()
        self.error.setWordWrap(True)
        set_prop(self.error, role="pill", tone="danger")
        self.error.setVisible(False)
        lay.addWidget(self.error)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.cancel_button = QPushButton("Annuler")
        set_prop(self.cancel_button, kind="flat")
        self.save_button = QPushButton("Enregistrer")
        set_prop(self.save_button, kind="primary")
        self.cancel_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(self.save)
        bottom.addWidget(self.cancel_button)
        bottom.addWidget(self.save_button)
        lay.addLayout(bottom)

        for h in self.config.hosts:
            self.add_host(h)
        self._update_summary()
        self._start(lambda: self._relay.master.emit(self._safe_master()))

    # -- table

    def add_host(self, host: Host) -> int:
        self._syncing = True
        try:
            r = self.table.rowCount()
            self.table.insertRow(r)
            on = QTableWidgetItem()
            on.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable)
            on.setCheckState(Qt.CheckState.Checked if host.enabled else Qt.CheckState.Unchecked)
            self.table.setItem(r, C_ON, on)
            for c, v in ((C_LABEL, host.label), (C_ADDR, host.address), (C_USER, host.user),
                         (C_PORT, str(host.port)), (C_SLOTS, str(host.slots))):
                self.table.setItem(r, c, QTableWidgetItem(v))
            state = QTableWidgetItem("non testé")
            state.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            state.setData(Qt.ItemDataRole.UserRole, host.foam_bashrc)
            self.table.setItem(r, C_STATE, state)
        finally:
            self._syncing = False
        if not host.address:
            self.table.setCurrentCell(r, C_ADDR)
            self.table.editItem(self.table.item(r, C_ADDR))
        self._update_summary()
        return r

    def host(self, r: int) -> Host:
        def text(c: int) -> str:
            it = self.table.item(r, c)
            return it.text().strip() if it else ""

        def number(c: int, default: int) -> int:
            try:
                return int(text(c))
            except ValueError:
                return default

        on = self.table.item(r, C_ON)
        state = self.table.item(r, C_STATE)
        return Host(address=text(C_ADDR), user=text(C_USER), port=number(C_PORT, 22),
                    slots=number(C_SLOTS, 0), label=text(C_LABEL),
                    foam_bashrc=(state.data(Qt.ItemDataRole.UserRole) or "") if state else "",
                    enabled=bool(on and on.checkState() == Qt.CheckState.Checked))

    def hosts(self) -> list[Host]:
        return [self.host(r) for r in range(self.table.rowCount())]

    def current_config(self) -> ClusterConfig:
        return ClusterConfig(enabled=self.enabled.isChecked(),
                             hosts=[h for h in self.hosts() if h.address],
                             network=self.network.text().strip(),
                             port_min=self.port_min.value())

    def _selected_rows(self) -> list[int]:
        return sorted({i.row() for i in self.table.selectedIndexes()})

    def remove_selected(self) -> None:
        for r in reversed(self._selected_rows()):
            self.table.removeRow(r)
        self.checks.clear()
        self._update_summary()
        self._update_install_button()

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._syncing or item.column() == C_STATE:
            return
        self.checks.pop(item.row(), None)
        self._set_state(item.row(), "non testé", "")
        self._update_summary()
        self._update_install_button()

    def _set_state(self, r: int, text: str, tone: str) -> None:
        it = self.table.item(r, C_STATE)
        if it is None:
            return
        if tone == "error":
            self.detail.setText(f"{self.host(r).name} : {text.removeprefix('✗ ')}")
            self.detail.setVisible(True)
        self._syncing = True
        try:
            it.setText(text)
            it.setToolTip(text)
            colors = {"ok": "#2e7d32", "error": "#c62828", "busy": "#9e9e9e"}
            it.setForeground(QGuiApplication.palette().text() if not tone else
                             _brush(colors[tone]))
        finally:
            self._syncing = False

    def _update_summary(self) -> None:
        cfg = self.current_config()
        hosts = [h for h in cfg.hosts if h.enabled]
        remote = sum(h.slots for h in hosts if h.problem() is None)
        here = f"{self.local_cores} cœurs ici" if self.local_cores else "les cœurs de cet ordinateur"
        if not cfg.enabled or not hosts:
            self.total.setText(f"Calcul sur cet ordinateur seul ({here}).")
        else:
            self.total.setText(f"Calcul réparti : {here} + {remote} cœurs sur "
                               f"{len(hosts)} autre{'s' if len(hosts) > 1 else ''} ordinateur"
                               f"{'s' if len(hosts) > 1 else ''}.")

    # -- tests

    def _start(self, fn: Callable[[], None]) -> None:
        t = threading.Thread(target=fn, daemon=True)
        self._threads.append(t)
        t.start()

    def _safe_master(self) -> MasterInfo:
        try:
            return self._master_fn()
        except Exception as e:  # noqa: BLE001 - shown in the dialog
            return MasterInfo(error=str(e))

    def test_rows(self, rows) -> None:
        cfg = self.current_config()
        for r in rows:
            host = self.host(r)
            problem = host.problem()
            if problem:
                self._on_checked(r, HostCheck(False, problem))
                continue
            self._set_state(r, "test en cours…", "busy")

            def work(r=r, host=host) -> None:
                try:
                    res = self._check_fn(host, cfg)
                except Exception as e:  # noqa: BLE001
                    res = HostCheck(False, f"test impossible : {e}")
                self._relay.checked.emit(r, res)

            self._start(work)

    def _on_checked(self, r: int, res: HostCheck) -> None:
        if r >= self.table.rowCount():
            return
        self.checks[r] = res
        self._set_state(r, ("✓ " if res.ok else "✗ ") + res.message, "ok" if res.ok else "error")
        if res.ok and res.cores:
            label = self.table.item(r, C_LABEL)
            if label is not None and not label.text().strip() and res.details.get("node_host"):
                self._syncing = True
                label.setText(res.details["node_host"])
                self._syncing = False
        if not res.ok and res.installable:
            self._set_state(r, "✗ " + res.message + " → « Installer OpenFOAM »", "error")
        self._update_install_button()

    # -- OpenFOAM installation on a node

    def local_version(self) -> str:
        """OpenFOAM version of this computer, as the tests saw it ("" if unknown)."""
        for c in self.checks.values():
            v = c.details.get("local_version")
            if v:
                return v
        return ""

    def installable_rows(self) -> list[int]:
        return [r for r in self._selected_rows()
                if r in self.checks and self.checks[r].installable and r not in self.installing]

    def _update_install_button(self) -> None:
        self.install_button.setEnabled(bool(self.installable_rows()))

    def _password_prompt(self, host: Host, version: str) -> str | None:
        from PySide6.QtWidgets import QInputDialog, QLineEdit

        who = f"{host.user}@{host.address}" if host.user else host.address
        text, ok = QInputDialog.getText(
            self, "Installer OpenFOAM",
            f"OpenFOAM {version} va être installé sur {host.name}, comme sur cet "
            "ordinateur (dépôt openfoam.com, quelques minutes, environ 1 Go).\n\n"
            f"Mot de passe Linux de {who} (pour sudo). Laissez vide si sudo n'en demande "
            "pas. Il n'est pas enregistré.", QLineEdit.EchoMode.Password)
        return text if ok else None

    def install_selected(self) -> None:
        for r in self.installable_rows():
            self.install_row(r)

    def install_row(self, r: int) -> bool:
        host = self.host(r)
        version = self.local_version()
        shown = version or openfoam_package()[0]
        password = self._ask_password(host, shown)
        if password is None:
            return False
        self.installing.add(r)
        self._update_install_button()
        self._set_state(r, "installation d'OpenFOAM… 0 %", "busy")
        self.detail.setVisible(False)
        self.log_label.setVisible(True)
        self.log.setVisible(True)
        self.log.appendPlainText(f"=== Installation d'OpenFOAM {shown} sur {host.name} ===")

        def work() -> None:
            try:
                res = self._install_fn(
                    host, password, version,
                    on_line=lambda t: self._relay.install_line.emit(r, t),
                    on_progress=lambda f: self._relay.install_progress.emit(r, f))
            except Exception as e:  # noqa: BLE001
                res = InstallResult(False, f"installation impossible : {e}")
            self._relay.installed.emit(r, res)

        self._start(work)
        return True

    def _on_install_progress(self, r: int, frac: float) -> None:
        if r in self.installing:
            self._set_state(r, f"installation d'OpenFOAM… {round(100 * frac)} %", "busy")

    def _on_install_line(self, _r: int, text: str) -> None:
        self.log.appendPlainText(text)

    def _on_installed(self, r: int, res: InstallResult) -> None:
        self.installing.discard(r)
        self.log.appendPlainText(("✓ " if res.ok else "✗ ") + res.message)
        if r >= self.table.rowCount():
            return
        if not res.ok:
            self._set_state(r, "✗ " + res.message, "error")
            self._update_install_button()
            return
        state = self.table.item(r, C_STATE)
        if state is not None and res.foam_bashrc:
            state.setData(Qt.ItemDataRole.UserRole, res.foam_bashrc)
        self.checks.pop(r, None)
        self._set_state(r, res.message + ", nouveau test…", "busy")
        self.test_rows([r])

    def _on_master(self, info: MasterInfo) -> None:
        self.master = info
        if info.error or not info.public_key:
            self.master_label.setText("La clé SSH de cet ordinateur n'a pas pu être lue : "
                                      f"{info.error or 'inconnue'}. OpenFOAM (WSL sous "
                                      "Windows) doit être installé.")
            return
        ips = ", ".join(info.addresses) or "inconnue"
        self.master_label.setText(
            f"Adresse sur le réseau : {ips}. Pour autoriser cet ordinateur sur une machine, "
            "copiez la commande ci-contre et collez-la dans le terminal Linux (Ubuntu) de "
            "cette machine.")
        self.key_edit.setText(info.public_key)
        self.copy_auth_button.setEnabled(True)

    def authorize_text(self) -> str:
        return authorize_command(self.master.public_key) if self.master else ""

    def copy_authorize(self) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None and self.master:
            cb.setText(self.authorize_text())

    # -- save

    def save(self) -> bool:
        cfg = self.current_config()
        problem = cfg.problem()
        if problem is None and cfg.enabled and not cfg.active():
            problem = "ajoutez au moins un ordinateur actif, ou décochez « Utiliser ces ordinateurs »"
        if problem:
            self.error.setText(problem)
            self.error.setVisible(True)
            return False
        try:
            cfg.save(self.path)
        except OSError as e:
            self.error.setText(f"Enregistrement impossible : {e}")
            self.error.setVisible(True)
            return False
        self.config = cfg
        self.saved.emit(cfg)
        self.accept()
        return True


def _brush(color: str):
    from PySide6.QtGui import QBrush, QColor

    return QBrush(QColor(color))
