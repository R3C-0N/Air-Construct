"""Startup "Accueil" window: recent projects on the left, ways to start on the right.

Shown over the main window at launch (unless « Afficher cette fenêtre au démarrage » is
off, then the last project is reopened) and from Fichier > Accueil. Every action calls
the main window, and the dialog closes once a project is open.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, cad
from ..case import Case
from .project import Project, physics_part
from .run import format_duration
from .theme import COLORS, set_prop

SHOW_KEY = "startup/show_welcome"
DOC_URL = "https://github.com/R3C-0N/Air-Construct#readme"
DONE = ("converged", "finished")
MONTHS = ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.",
          "oct.", "nov.", "déc.")


def show_at_startup(settings) -> bool:
    return bool(settings.value(SHOW_KEY, True, type=bool))


# ---------------------------------------------------------------------- data
def open_history(root: Path):
    """The run history of the runs folder, or None when there is none yet (never
    creates the folder)."""
    if not (Path(root) / "history.sqlite").is_file():
        return None
    try:
        from ..runs import RunStore

        return RunStore(root)
    except Exception:  # noqa: BLE001 - the history is a convenience
        return None


def finished_runs(store) -> list:
    """Finished runs with results, newest first."""
    if store is None:
        return []
    try:
        return [r for r in store.list() if r.status in DONE and r.summary]
    except Exception:  # noqa: BLE001
        return []


def fields_are_current(runs: list, rec) -> bool:
    """True when no newer run wrote to ``rec``'s folder (the window reuses one folder
    per case, so only the newest run of a folder can read its fields back)."""
    for r in runs:
        if r.id == rec.id:
            return True
        if r.case_dir and r.case_dir == rec.case_dir:
            return False
    return True


def short_date(when: datetime, now: datetime | None = None) -> str:
    now = now or datetime.now().astimezone()
    if when.date() == now.date():
        return f"aujourd’hui, {when:%H:%M}"
    if (now.date() - when.date()).days == 1:
        return f"hier, {when:%H:%M}"
    text = f"{when.day} {MONTHS[when.month - 1]}"
    return text if when.year == now.year else f"{text} {when.year}"


def run_date(rec) -> datetime | None:
    for s in (rec.ended_at, rec.created_at):
        try:
            return datetime.fromisoformat(s).astimezone()
        except (TypeError, ValueError):
            continue
    return None


@dataclass
class RecentEntry:
    path: str
    name: str
    when: str
    status: str
    tone: str  # pill tone: success, warning, info, error

    @property
    def missing(self) -> bool:
        return self.tone == "error"


def _normalized(data: dict) -> dict | None:
    try:
        return Case.model_validate(physics_part(data)).model_dump(mode="json")
    except Exception:  # noqa: BLE001
        return None


def recent_entry(path: str, runs: list, now: datetime | None = None) -> RecentEntry:
    """A recent project and the state of its results in the run history."""
    p = Path(path)
    if not p.is_file():
        return RecentEntry(path, p.stem, "", "Introuvable", "error")
    when = short_date(datetime.fromtimestamp(p.stat().st_mtime).astimezone(), now)
    if p.suffix.lower() in cad.SUFFIXES:
        return RecentEntry(path, p.stem, when, "Fichier CAO", "info")
    try:
        data = Project.read_file(p)
    except Exception:  # noqa: BLE001
        return RecentEntry(path, p.stem, when, "Illisible", "error")
    name = str(data.get("name") or p.stem)
    case = _normalized(data)
    if case is None:
        return RecentEntry(path, name, when, "À compléter", "warning")
    last = next((r for r in runs if r.name == name), None)
    if last is None:
        return RecentEntry(path, name, when, "Pas encore calculé", "info")
    try:
        same = last.case.model_dump(mode="json") == case
    except Exception:  # noqa: BLE001
        same = False
    return (RecentEntry(path, name, when, "Résultats à jour", "success") if same
            else RecentEntry(path, name, when, "Résultats périmés", "warning"))


def recent_entries(paths: list[str], runs: list) -> list[RecentEntry]:
    now = datetime.now().astimezone()
    return [recent_entry(p, runs, now) for p in paths]


# ---------------------------------------------------------------------- widgets
def _card() -> QFrame:
    f = QFrame()
    f.setObjectName("welcomeCard")
    f.setStyleSheet(f"QFrame#welcomeCard {{ background: {COLORS['card']}; "
                    f"border: 1px solid {COLORS['card_border']}; border-radius: 12px; }}")
    return f


class RecentRow(QWidget):
    def __init__(self, e: RecentEntry, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.entry = e
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(12)
        icon = QLabel("▣")
        icon.setFixedWidth(26)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet("font-size: 20px; color: "
                           f"{COLORS['subtle'] if e.missing else COLORS['accent']};")
        lay.addWidget(icon)
        col = QVBoxLayout()
        col.setSpacing(1)
        self.title = QLabel(e.name)
        self.title.setStyleSheet("font-weight: 600; font-size: 14px;"
                                 + (f" color: {COLORS['subtle']};" if e.missing else ""))
        where = QLabel(e.path)
        set_prop(where, role="muted")
        col.addWidget(self.title)
        col.addWidget(where)
        lay.addLayout(col, 1)
        right = QVBoxLayout()
        right.setSpacing(3)
        date = QLabel(e.when)
        set_prop(date, role="muted")
        date.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.pill = QLabel(e.status)
        set_prop(self.pill, role="pill", tone=e.tone)
        pill_row = QHBoxLayout()
        pill_row.addStretch(1)
        pill_row.addWidget(self.pill)
        right.addWidget(date)
        right.addLayout(pill_row)
        lay.addLayout(right)
        for w in (icon, self.title, where, date, self.pill):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)


class ActionCard(QPushButton):
    """A big button: glyph, title and one line of explanation."""

    def __init__(self, glyph: str, title: str, subtitle: str, primary: bool = False,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("actionCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(title)
        self.setToolTip(subtitle)
        bg, border, hover = ((COLORS["accent"], COLORS["accent"], COLORS["accent_dark"])
                             if primary else
                             (COLORS["card"], COLORS["input_border"], COLORS["hover"]))
        self.setStyleSheet(
            f"QPushButton#actionCard {{ background: {bg}; border: 1px solid {border}; "
            f"border-radius: 8px; min-height: 60px; max-height: 60px; padding: 0; }}"
            f"QPushButton#actionCard:hover {{ background: {hover}; }}")
        fg = "white" if primary else COLORS["text"]
        soft = "#DCE6FF" if primary else COLORS["muted"]
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 8, 14, 8)
        lay.setSpacing(12)
        icon = QLabel(glyph)
        icon.setFixedWidth(26)
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon.setStyleSheet("font-size: 20px; background: transparent; "
                           f"color: {'white' if primary else COLORS['accent']};")
        col = QVBoxLayout()
        col.setSpacing(0)
        t = QLabel(title)
        t.setStyleSheet(f"font-weight: 600; font-size: 14px; background: transparent; color: {fg};")
        s = QLabel(subtitle)
        s.setStyleSheet(f"font-size: 12px; background: transparent; color: {soft};")
        col.addWidget(t)
        col.addWidget(s)
        lay.addWidget(icon)
        lay.addLayout(col, 1)
        for w in (icon, t, s):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)


class LinkButton(QPushButton):
    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(f"›  {text}", parent)
        set_prop(self, kind="flat")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet("text-align: left; padding: 2px 4px; min-height: 26px; font-weight: 500; "
                           f"color: {COLORS['text_secondary']};")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)


class RunHistoryDialog(QDialog):
    """The finished runs of the runs folder; :attr:`chosen` is the one to open."""

    COLUMNS = ("Projet", "Date", "État", "Itérations", "Durée", "T max pièces")

    def __init__(self, runs: list, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Historique des calculs")
        self.setModal(True)
        self.resize(820, 460)
        self.runs = runs
        self.chosen = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)
        title = QLabel("Historique des calculs")
        title.setStyleSheet("font-size: 18px; font-weight: 700;")
        lay.addWidget(title)
        sub = QLabel("Les calculs terminés du dossier des calculs. Ouvrir un calcul ouvre "
                     "son projet et affiche ses résultats.")
        set_prop(sub, role="muted")
        sub.setWordWrap(True)
        lay.addWidget(sub)
        self.table = QTableWidget(len(runs), len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, r in enumerate(runs):
            for j, text in enumerate(self.row(r)):
                self.table.setItem(i, j, QTableWidgetItem(text))
        self.table.itemDoubleClicked.connect(lambda _item: self.open_selected())
        lay.addWidget(self.table, 1)
        if not runs:
            none = QLabel("Aucun calcul terminé pour l’instant.")
            set_prop(none, role="muted")
            lay.addWidget(none)
        row = QHBoxLayout()
        row.addStretch(1)
        close = QPushButton("Fermer")
        close.clicked.connect(self.reject)
        self.open_button = QPushButton("Ouvrir le calcul")
        set_prop(self.open_button, kind="primary")
        self.open_button.setEnabled(bool(runs))
        self.open_button.clicked.connect(self.open_selected)
        row.addWidget(close)
        row.addWidget(self.open_button)
        lay.addLayout(row)
        if runs:
            self.table.selectRow(0)

    @staticmethod
    def row(r) -> tuple[str, ...]:
        when = run_date(r)
        comps = (r.summary or {}).get("components") or []
        tmax = max((c.get("t_max_c", float("nan")) for c in comps), default=float("nan"))
        return (r.name,
                short_date(when) if when else "",
                "convergé" if r.status == "converged" else "terminé",
                str(r.iterations or ""),
                format_duration(r.wall_time_s) if r.wall_time_s else "",
                "" if math.isnan(tmax) else f"{tmax:.1f} °C")

    def open_selected(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return
        self.chosen = self.runs[rows[0].row()]
        self.accept()


# ---------------------------------------------------------------------- dialog
class WelcomeDialog(QDialog):
    """The startup window. ``win`` is the MainWindow it acts on."""

    def __init__(self, win, parent: QWidget | None = None) -> None:
        super().__init__(parent if parent is not None else win)
        self.win = win
        self.setWindowTitle("Air-Construct")
        self.setModal(True)
        self.setObjectName("welcome")
        self.setStyleSheet(f"QDialog#welcome {{ background: {COLORS['background']}; }}")
        self.resize(1080, 640)
        self.quit_requested = False
        #: injectable for tests: is OpenFOAM reachable now? -> (ok, message)
        self.check_backend = None
        self.store = open_history(win.work_dir)
        self.runs = finished_runs(self.store)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 22, 24, 18)
        outer.setSpacing(16)

        head = QHBoxLayout()
        hv = QVBoxLayout()
        hv.setSpacing(2)
        h = QLabel("Air-Construct")
        h.setStyleSheet("font-size: 22px; font-weight: 700;")
        hs = QLabel("Simulation de flux d’air et de températures")
        set_prop(hs, role="muted")
        hv.addWidget(h)
        hv.addWidget(hs)
        head.addLayout(hv)
        head.addStretch(1)
        version = QLabel(f"v{__version__}")
        set_prop(version, role="pill", tone="info")
        head.addWidget(version, 0, Qt.AlignmentFlag.AlignTop)
        outer.addLayout(head)

        body = QHBoxLayout()
        body.setSpacing(16)
        body.addWidget(self._build_recent(), 1)
        body.addWidget(self._build_actions())
        outer.addLayout(body, 1)

        bottom = QHBoxLayout()
        self.show_check = QCheckBox("Afficher cette fenêtre au démarrage")
        self.show_check.setChecked(show_at_startup(win.settings))
        self.show_check.toggled.connect(lambda on: win.settings.setValue(SHOW_KEY, bool(on)))
        bottom.addWidget(self.show_check)
        bottom.addStretch(1)
        self.quit_button = QPushButton("Quitter")
        self.quit_button.clicked.connect(self.quit_app)
        bottom.addWidget(self.quit_button)
        outer.addLayout(bottom)
        self.open_button.setFocus()

    # ------------------------------------------------------------------ left
    def _build_recent(self) -> QFrame:
        card = _card()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 16, 16, 12)
        lay.setSpacing(6)
        top = QHBoxLayout()
        sec = QLabel("PROJETS RÉCENTS")
        set_prop(sec, role="section")
        top.addWidget(sec)
        top.addStretch(1)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Rechercher…")
        self.search.setClearButtonEnabled(True)
        self.search.setFixedWidth(200)
        self.search.textChanged.connect(self._filter)
        top.addWidget(self.search)
        lay.addLayout(top)
        lay.addSpacing(4)

        self.recent_list = QListWidget()
        self.recent_list.setFrameShape(QFrame.Shape.NoFrame)
        self.recent_list.setStyleSheet(
            "QListWidget { background: transparent; border: 0; outline: 0; }"
            "QListWidget::item { border-radius: 8px; margin: 1px 0; }"
            f"QListWidget::item:selected {{ background: {COLORS['accent_soft']}; }}"
            f"QListWidget::item:hover:!selected {{ background: {COLORS['hover']}; }}")
        self.recent_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.recent_list.customContextMenuRequested.connect(self._recent_menu)
        self.recent_list.itemDoubleClicked.connect(lambda _item: self.open_selected())
        self.recent_list.currentItemChanged.connect(lambda *_: self._sync_open_button())
        lay.addWidget(self.recent_list, 1)
        self.empty_label = QLabel("Aucun projet récent. Commencez par un nouveau projet, "
                                  "ou ouvrez un fichier.")
        set_prop(self.empty_label, role="muted")
        self.empty_label.setWordWrap(True)
        lay.addWidget(self.empty_label)

        foot = QHBoxLayout()
        hint = QLabel("Double-clic pour ouvrir · clic droit : retirer de la liste, "
                      "ouvrir le dossier")
        set_prop(hint, role="muted")
        foot.addWidget(hint)
        foot.addStretch(1)
        self.open_button = QPushButton("Ouvrir")
        set_prop(self.open_button, kind="primary")
        self.open_button.setMinimumWidth(110)
        self.open_button.clicked.connect(self.open_selected)
        foot.addWidget(self.open_button)
        lay.addLayout(foot)
        self.fill_recent()
        return card

    def fill_recent(self) -> None:
        self.recent_list.clear()
        self.entries = recent_entries(self.win.recent_files(), self.runs)
        for e in self.entries:
            item = QListWidgetItem()
            row = RecentRow(e)
            item.setSizeHint(row.sizeHint())
            item.setData(Qt.ItemDataRole.UserRole, e.path)
            self.recent_list.addItem(item)
            self.recent_list.setItemWidget(item, row)
        self.empty_label.setVisible(not self.entries)
        self.recent_list.setVisible(bool(self.entries))
        first = next((i for i, e in enumerate(self.entries) if not e.missing), None)
        if first is not None:
            self.recent_list.setCurrentRow(first)
        self._filter(self.search.text())
        self._sync_open_button()

    def _filter(self, text: str) -> None:
        t = text.strip().lower()
        for i, e in enumerate(self.entries):
            hide = bool(t) and t not in e.name.lower() and t not in e.path.lower()
            self.recent_list.item(i).setHidden(hide)

    def selected_entry(self) -> RecentEntry | None:
        item = self.recent_list.currentItem()
        if item is None or item.isHidden():
            return None
        return self.entries[self.recent_list.row(item)]

    def _sync_open_button(self) -> None:
        e = self.selected_entry()
        self.open_button.setEnabled(e is not None and not e.missing)

    def open_selected(self) -> bool:
        e = self.selected_entry()
        if e is None:
            return False
        if e.missing:
            ans = QMessageBox.question(self, "Projet introuvable",
                                       f"{e.path}\nn’existe plus. Le retirer de la liste ?")
            if ans == QMessageBox.StandardButton.Yes:
                self.remove_recent(e.path)
            return False
        return self._done(self.win.load_case(Path(e.path)))

    def remove_recent(self, path: str) -> None:
        self.win.remove_recent(path)
        self.fill_recent()

    def _recent_menu(self, pos: QPoint) -> None:
        item = self.recent_list.itemAt(pos)
        if item is None:
            return
        self.recent_list.setCurrentItem(item)
        e = self.entries[self.recent_list.row(item)]
        menu = QMenu(self)
        a_open = menu.addAction("Ouvrir")
        a_open.setEnabled(not e.missing)
        a_dir = menu.addAction("Ouvrir le dossier")
        a_dir.setEnabled(Path(e.path).parent.is_dir())
        menu.addSeparator()
        a_rm = menu.addAction("Retirer de la liste")
        chosen = menu.exec(self.recent_list.viewport().mapToGlobal(pos))
        if chosen is a_open:
            self.open_selected()
        elif chosen is a_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(e.path).parent)))
        elif chosen is a_rm:
            self.remove_recent(e.path)

    # ------------------------------------------------------------------ right
    def _build_actions(self) -> QFrame:
        card = _card()
        card.setFixedWidth(330)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 16, 16, 16)
        lay.setSpacing(10)
        sec = QLabel("COMMENCER")
        set_prop(sec, role="section")
        lay.addWidget(sec)
        self.new_button = ActionCard("＋", "Nouveau projet",
                                     "Boîte vide, carte, rack 1U, alimentation…", primary=True)
        self.new_button.clicked.connect(self.new_project)
        self.file_button = ActionCard("▤", "Ouvrir un fichier…", "Un projet .yaml enregistré")
        self.file_button.clicked.connect(self.open_file)
        self.cad_button = ActionCard("⬡", "Importer un fichier CAO",
                                     "STEP / STL, une pièce par corps")
        self.cad_button.clicked.connect(self.import_cad)
        self.example_button = ActionCard("★", "Ouvrir l’exemple",
                                         "La carte électronique, prête à calculer")
        self.example_button.clicked.connect(self.open_example)
        for b in (self.new_button, self.file_button, self.cad_button, self.example_button):
            lay.addWidget(b)
        lay.addSpacing(6)
        sec2 = QLabel("AUTRES")
        set_prop(sec2, role="section")
        lay.addWidget(sec2)
        self.last_run_button = LinkButton("Reprendre le dernier calcul")
        self.last_run_button.clicked.connect(self.open_last_run)
        if self.runs:
            r = self.runs[0]
            when = run_date(r)
            self.last_run_button.setToolTip(
                f"{r.name}" + (f", {short_date(when)}" if when else "")
                + " : ouvre le projet et affiche ses résultats")
        else:
            self.last_run_button.setEnabled(False)
            self.last_run_button.setToolTip("Aucun calcul terminé pour l’instant")
        self.history_button = LinkButton("Historique des calculs")
        self.history_button.clicked.connect(self.show_history)
        self.foam_button = LinkButton("Vérifier l’installation d’OpenFOAM")
        self.foam_button.clicked.connect(self.check_openfoam)
        self.foam_label = QLabel("")
        self.foam_label.setWordWrap(True)
        self.foam_label.setStyleSheet("font-size: 12px; padding: 0 4px 0 22px;")
        self.foam_label.hide()
        self.doc_button = LinkButton("Documentation et tutoriel")
        self.doc_button.setToolTip(DOC_URL)
        self.doc_button.clicked.connect(self.open_docs)
        for w in (self.last_run_button, self.history_button, self.foam_button,
                  self.foam_label, self.doc_button):
            lay.addWidget(w)
        lay.addStretch(1)
        return card

    def _done(self, ok: bool) -> bool:
        if ok:
            self.accept()
        return bool(ok)

    def new_project(self) -> bool:
        return self._done(self.win.new_project())

    def open_file(self) -> bool:
        return self._done(self.win.open_case())

    def import_cad(self) -> bool:
        path, _ = QFileDialog.getOpenFileName(self, "Importer un fichier CAO", "",
                                              cad.FILE_FILTER)
        return self._done(bool(path) and self.win.new_project_from_cad(Path(path)))

    def open_example(self) -> bool:
        return self._done(self.win.open_example())

    def open_last_run(self) -> bool:
        if not self.runs:
            return False
        return self._done(self.win.open_run(self.runs[0], self.runs))

    def show_history(self) -> bool:
        dlg = RunHistoryDialog(self.runs, self)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.chosen is None:
            return False
        return self._done(self.win.open_run(dlg.chosen, self.runs))

    def check_openfoam(self) -> bool:
        """Check now; when OpenFOAM is missing, close and open the installation dialog."""
        check = self.check_backend or self.win.check_openfoam
        start = time.monotonic()
        self.setCursor(Qt.CursorShape.WaitCursor)
        try:
            ok, msg = check()
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, str(exc)
        finally:
            self.unsetCursor()
        self.foam_label.show()
        if ok:
            took = time.monotonic() - start
            self.foam_label.setText(f"✓ OpenFOAM est prêt ({msg})" if msg else
                                    "✓ OpenFOAM est prêt")
            self.foam_label.setStyleSheet(self.foam_label.styleSheet()
                                          + f" color: {COLORS['success']};")
            self.foam_label.setToolTip(f"vérifié en {took:.1f} s")
            return True
        self.foam_label.setText("OpenFOAM est introuvable : ouverture de l’installation…")
        self.accept()
        self.win.offer_openfoam_setup()
        return False

    def open_docs(self) -> None:
        QDesktopServices.openUrl(QUrl(DOC_URL))

    def quit_app(self) -> None:
        self.quit_requested = True
        self.reject()
