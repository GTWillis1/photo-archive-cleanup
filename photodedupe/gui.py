"""Three-pane Qt review window."""
from __future__ import annotations

import datetime as _dt
import os
import subprocess
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

import numpy as np
from PySide6.QtCore import QCoreApplication, QObject, QSettings, QSize, Qt, QThread, Signal
from PySide6.QtGui import (
    QAction, QBrush, QColor, QFont, QIcon, QImage, QKeySequence, QPainter,
    QPalette, QPixmap, QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QDialog, QDialogButtonBox,
    QFileDialog, QFormLayout, QFrame, QSpinBox,
    QHBoxLayout, QHeaderView, QLabel, QListWidget, QListWidgetItem,
    QMainWindow, QMessageBox, QProgressDialog, QPushButton, QSizePolicy,
    QSlider, QSplitter, QStyleFactory, QTableWidget, QTableWidgetItem,
    QToolBar, QVBoxLayout, QWidget,
)

from . import index as idx
from .actions import Remover, UndoStack
from .imaging import open_image, to_rgb
from .matcher import DEFAULT_MAX_DIST, DEFAULT_MIN_CONFIDENCE, MAX_MAX_DIST, Match, Matcher

DISPLAY_SIDE = 1800
THUMB_SIDE = 160
GOOD = QColor("#4caf50")
BAD = QColor("#e57373")
CONF_COLORS = {
    "Exact copy": "#4caf50", "Visually identical": "#4caf50", "Near-identical": "#8bc34a",
    "Very likely": "#cddc39", "Likely": "#ffc107", "Possible": "#ff9800", "Weak": "#e57373",
    "Similar, colours differ": "#b39ddb",
}


# Helpers ----------------------------------------------------------------------
def human_size(n: Optional[int]) -> str:
    if n is None:
        return "—"
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(f) < 1024 or unit == "TB":
            return f"{f:.0f} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{n} B"


def fmt_mtime(ns: Optional[int]) -> str:
    if not ns:
        return "—"
    return _dt.datetime.fromtimestamp(ns / 1e9).strftime("%Y-%m-%d %H:%M")


def fmt_exif_date(s: Optional[str]) -> str:
    if not s:
        return "—"
    if len(s) >= 19 and s[4] == ":" and s[7] == ":":
        return s[:10].replace(":", "-") + s[10:19]
    return s


def reveal_in_file_manager(path: str) -> None:
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
    except Exception:
        pass


def open_in_default_app(path: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


# Background image loading --------------------------------------------------------
class ImageLoader(QObject):
    loaded = Signal(str, int)  # path, side

    def __init__(self):
        super().__init__()
        self._pool = ThreadPoolExecutor(max_workers=3)
        self._lock = threading.Lock()
        self._cache: "OrderedDict[tuple, QImage]" = OrderedDict()
        self._errors: dict = {}
        self._pending: set = set()
        self._limits = {DISPLAY_SIDE: 24, THUMB_SIDE: 600}

    def get(self, path: str, side: int) -> Optional[QImage]:
        with self._lock:
            img = self._cache.get((path, side))
            if img is not None:
                self._cache.move_to_end((path, side))
            return img

    def error(self, path: str) -> Optional[str]:
        return self._errors.get(path)

    def request(self, path: str, side: int) -> None:
        key = (path, side)
        with self._lock:
            if key in self._cache or key in self._pending:
                return
            self._pending.add(key)
        self._pool.submit(self._load, path, side)

    def forget(self, path: str) -> None:
        with self._lock:
            for k in [k for k in self._cache if k[0] == path]:
                del self._cache[k]
            self._errors.pop(path, None)

    def _load(self, path: str, side: int) -> None:
        img = QImage()
        try:
            # read into memory first so no file handle stays open (Windows locks)
            with open(path, "rb") as f:
                data = f.read()
            im = to_rgb(open_image(path, data=data, max_side=side))
            w, h = im.size
            img = QImage(im.tobytes(), w, h, 3 * w, QImage.Format.Format_RGB888).copy()
        except Exception as e:
            self._errors[path] = f"{type(e).__name__}: {e}"
        with self._lock:
            self._pending.discard((path, side))
            self._cache[(path, side)] = img
            n = sum(1 for k in self._cache if k[1] == side)
            for k in list(self._cache):
                if n <= self._limits.get(side, 50):
                    break
                if k[1] == side:
                    del self._cache[k]
                    n -= 1
        self.loaded.emit(path, side)


# Widgets ---------------------------------------------------------------------------
class ImageView(QWidget):
    def __init__(self):
        super().__init__()
        self._img: Optional[QImage] = None
        self._scaled: Optional[QPixmap] = None
        self._msg = ""
        self.path: Optional[str] = None
        self.setMinimumSize(200, 200)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setToolTip("Double-click to open in your default image viewer")

    def set_image(self, img: Optional[QImage], msg: str = "") -> None:
        self._img = img if img is not None and not img.isNull() else None
        self._scaled = None
        self._msg = msg
        self.update()

    def resizeEvent(self, e):
        self._scaled = None
        super().resizeEvent(e)

    def mouseDoubleClickEvent(self, e):
        if self.path:
            open_in_default_app(self.path)

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#1b1b1b"))
        if self._img is None:
            p.setPen(QColor("#888"))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self._msg)
            return
        dpr = self.devicePixelRatioF()
        target = QSize(int(self.width() * dpr), int(self.height() * dpr))
        if self._scaled is None or self._scaled.size() != self._img.size().scaled(
            target, Qt.AspectRatioMode.KeepAspectRatio
        ):
            sc = self._img.scaled(target, Qt.AspectRatioMode.KeepAspectRatio,
                                  Qt.TransformationMode.SmoothTransformation)
            self._scaled = QPixmap.fromImage(sc)
            self._scaled.setDevicePixelRatio(dpr)
        w = self._scaled.width() / dpr
        h = self._scaled.height() / dpr
        x = (self.width() - w) / 2
        y = (self.height() - h) / 2
        p.drawPixmap(int(x), int(y), self._scaled)


def nofocus_button(text: str, tip: str = "") -> QPushButton:
    b = QPushButton(text)
    b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    if tip:
        b.setToolTip(tip)
    return b


class ImagePane(QFrame):
    def __init__(self, title: str):
        super().__init__()
        self.setFrameShape(QFrame.Shape.StyledPanel)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        self.title = QLabel(title)
        f = self.title.font()
        f.setBold(True)
        f.setPointSize(f.pointSize() + 1)
        self.title.setFont(f)
        self.view = ImageView()
        self.caption = QLabel("")
        self.caption.setWordWrap(True)
        self.caption.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.caption.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.buttons = QHBoxLayout()
        lay.addWidget(self.title)
        lay.addWidget(self.view, 1)
        lay.addWidget(self.caption)
        lay.addLayout(self.buttons)


# Background indexing -------------------------------------------------------------
class IndexWorker(QThread):
    progress = Signal(int, int, str)
    finished_ok = Signal(object, object, dict)  # rows, matcher, stats
    failed = Signal(str)

    def __init__(self, root, db, holding, workers, rescan, max_dist, skip_scan=False):
        super().__init__()
        self.root, self.db, self.holding = root, db, holding
        self.workers, self.rescan = workers, rescan
        self.max_dist, self.skip_scan = max_dist, skip_scan
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        try:
            if self.skip_scan:
                stats = {"analysed": 0, "seconds": 0}
            else:
                stats = idx.scan(
                    self.root, self.db, workers=self.workers, exclude=[self.holding],
                    progress=lambda a, b, m: self.progress.emit(a, b, m),
                    cancelled=lambda: self._cancel, rescan=self.rescan,
                )
            rows = [dict(r) for r in self.db.all_rows()]
            self.progress.emit(0, 0, f"Comparing {len(rows):,} images against each other…")
            m = Matcher(rows, max_dist=self.max_dist)
            stats["pairs"] = m.build(
                progress=lambda a, b: self.progress.emit(a, b, f"Comparing images… {a * 100 // max(b, 1)}%")
            )
            self.finished_ok.emit(rows, m, stats)
        except Exception as e:
            import traceback
            self.failed.emit("".join(traceback.format_exception(type(e), e, e.__traceback__)))


# Main window ---------------------------------------------------------------------
HELP_TEXT = """
<h3>Keyboard shortcuts</h3>
<table cellpadding=3>
<tr><td><b>Space</b> / <b>→</b></td><td>Next image to search</td></tr>
<tr><td><b>Backspace</b> / <b>←</b></td><td>Previous image</td></tr>
<tr><td><b>↑</b> / <b>↓</b></td><td>Select previous / next match</td></tr>
<tr><td><b>Delete</b> or <b>D</b></td><td>Remove the selected match</td></tr>
<tr><td><b>A</b></td><td>Remove ALL listed matches (keep current)</td></tr>
<tr><td><b>Shift+Delete</b> or <b>X</b></td><td>Remove the current image (keep matches)</td></tr>
<tr><td><b>Enter</b> or <b>M</b></td><td>Mark current image + its matches as done, go to next</td></tr>
<tr><td><b>Ctrl+Z</b></td><td>Undo last remove / mark done</td></tr>
<tr><td><b>E</b> / <b>Shift+E</b></td><td>Show selected match / current image in Explorer</td></tr>
<tr><td><b>[</b> / <b>]</b></td><td>Lower / raise the minimum confidence (5% steps)</td></tr>
<tr><td><b>F1</b> or <b>H</b></td><td>This help</td></tr>
</table>
<p>"Remove" never deletes outright: files are moved to the holding folder
(<code>{holding}</code>) keeping their folder structure, and logged in
<code>removal_log.csv</code>. Delete that folder yourself once you're happy.</p>
<h3>Confidence</h3>
<p>Each match gets a 0–100% confidence that it's a copy of the same photo (after
recompression, resizing, format change, rotation/mirroring, B&amp;W conversion or
light edits). <b>Minimum confidence</b> filters the list instantly:
90%+ near-identical only · 75% strict · <b>50% balanced (default)</b> · 35% thorough,
but expect similar-looking shots (bursts, re-takes).<br>
<b>Matching settings…</b> controls how deep the candidate search goes; raising it finds
heavily edited/cropped copies, and re-runs the comparison.</p>
<p>Double-click an image to open it in your default viewer.</p>
"""


class MainWindow(QMainWindow):
    def __init__(self, root: str, db_path: Optional[str], holding: Optional[str],
                 workers: Optional[int], rescan: bool = False,
                 min_confidence: Optional[int] = None, max_dist: Optional[int] = None):
        super().__init__()
        self.settings = QSettings()
        if min_confidence is not None:
            self.settings.setValue("min_confidence", int(min_confidence))
        if max_dist is not None:
            self.settings.setValue("max_dist", int(max_dist))
        self.max_dist = int(self.settings.value("max_dist", DEFAULT_MAX_DIST))
        self.workers = workers
        self.loader = ImageLoader()
        self.loader.loaded.connect(self._on_image_loaded)
        self.undo = UndoStack()
        self.rows: List[dict] = []
        self.matcher: Optional[Matcher] = None
        self.done = np.zeros(0, dtype=bool)
        self.pos = -1
        self.cur_matches: List[Match] = []
        self.removed_count = 0
        self.removed_bytes = 0
        self._build_ui()
        self._build_shortcuts()
        self.resize(1700, 950)
        self.open_library(root, db_path, holding, rescan)

    # UI construction ---------------------------------------------------------
    def _build_ui(self):
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.addToolBar(tb)
        act_open = QAction("Open folder…", self)
        act_open.triggered.connect(self.choose_folder)
        tb.addAction(act_open)
        act_rescan = QAction("Rescan", self)
        act_rescan.setToolTip("Pick up files added/changed outside this tool (only changed files are re-read)")
        act_rescan.triggered.connect(lambda: self.start_index(False))
        tb.addAction(act_rescan)
        tb.addSeparator()

        tb.addWidget(QLabel("  Minimum confidence: "))
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setSingleStep(5)
        self.slider.setPageStep(10)
        self.slider.setValue(int(self.settings.value("min_confidence", DEFAULT_MIN_CONFIDENCE)))
        self.slider.setFixedWidth(200)
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.slider.setToolTip(
            "Only list matches whose confidence is at least this. Changes apply instantly.\n"
            "90%+: near-identical only.  75%: strict.  50%: balanced (default).\n"
            "35% or lower: very thorough, but will also show similar-looking shots (bursts)."
        )
        self.slider.valueChanged.connect(self._threshold_changed)
        tb.addWidget(self.slider)
        self.slider_label = QLabel()
        self.slider_label.setMinimumWidth(150)
        tb.addWidget(self.slider_label)
        act_match = QAction("Matching settings…", self)
        act_match.setToolTip("Change the candidate search depth and re-run the comparison")
        act_match.triggered.connect(self.matching_settings)
        tb.addAction(act_match)
        tb.addSeparator()

        self.chk_skip_unique = QCheckBox("Skip images with no duplicates")
        self.chk_skip_unique.setChecked(self.settings.value("skip_unique", "true") == "true")
        self.chk_skip_done = QCheckBox("Skip images marked done")
        self.chk_skip_done.setChecked(self.settings.value("skip_done", "true") == "true")
        for c in (self.chk_skip_unique, self.chk_skip_done):
            c.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            c.toggled.connect(self._prefs_changed)
            tb.addWidget(c)
        tb.addSeparator()
        act_help = QAction("Shortcuts (F1)", self)
        act_help.triggered.connect(self.show_help)
        tb.addAction(act_help)

        # left: current image
        self.left = ImagePane("CURRENT IMAGE")
        b = nofocus_button("Remove current  [Shift+Del / X]", "Move the current image to the holding folder")
        b.clicked.connect(self.remove_current)
        self.left.buttons.addWidget(b)
        b = nofocus_button("Mark done  [Enter / M]", "Mark this image and its matches reviewed, go to next")
        b.clicked.connect(self.mark_done)
        self.left.buttons.addWidget(b)
        b = nofocus_button("Show in folder  [Shift+E]")
        b.clicked.connect(lambda: self._reveal(current=True))
        self.left.buttons.addWidget(b)

        # right: selected match
        self.right = ImagePane("SELECTED MATCH")
        b = nofocus_button("Remove this match  [Del / D]", "Move the selected match to the holding folder")
        b.clicked.connect(self.remove_selected)
        self.right.buttons.addWidget(b)
        b = nofocus_button("Show in folder  [E]")
        b.clicked.connect(lambda: self._reveal(current=False))
        self.right.buttons.addWidget(b)

        # middle: match list + comparison
        mid = QSplitter(Qt.Orientation.Vertical)
        top = QWidget()
        tl = QVBoxLayout(top)
        tl.setContentsMargins(4, 4, 4, 4)
        self.list_title = QLabel("MATCHES")
        f = self.list_title.font()
        f.setBold(True)
        self.list_title.setFont(f)
        self.list = QListWidget()
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list.setIconSize(QSize(72, 72))
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.currentRowChanged.connect(self._match_selected)
        btns = QHBoxLayout()
        b = nofocus_button("Remove all matches  [A]", "Keep the current image, move every listed match to the holding folder")
        b.clicked.connect(self.remove_all_matches)
        btns.addWidget(b)
        b = nofocus_button("Undo  [Ctrl+Z]")
        b.clicked.connect(self.undo_last)
        btns.addWidget(b)
        tl.addWidget(self.list_title)
        tl.addWidget(self.list, 1)
        tl.addLayout(btns)

        bottom = QWidget()
        bl = QVBoxLayout(bottom)
        bl.setContentsMargins(4, 4, 4, 4)
        lbl = QLabel("COMPARISON")
        lbl.setFont(f)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["", "Current", "Match"])
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.table.setWordWrap(True)
        self.verdict = QLabel("")
        self.verdict.setWordWrap(True)
        bl.addWidget(lbl)
        bl.addWidget(self.table, 1)
        bl.addWidget(self.verdict)
        mid.addWidget(top)
        mid.addWidget(bottom)
        mid.setSizes([420, 480])

        # nav bar under everything
        main = QSplitter(Qt.Orientation.Horizontal)
        main.addWidget(self.left)
        main.addWidget(mid)
        main.addWidget(self.right)
        main.setSizes([620, 460, 620])

        central = QWidget()
        cl = QVBoxLayout(central)
        cl.setContentsMargins(4, 4, 4, 4)
        cl.addWidget(main, 1)
        nav = QHBoxLayout()
        b = nofocus_button("◀  Previous  [Backspace]")
        b.clicked.connect(self.go_prev)
        nav.addWidget(b)
        self.pos_label = QLabel("")
        self.pos_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        nav.addWidget(self.pos_label, 1)
        b = nofocus_button("Next  [Space]  ▶")
        b.clicked.connect(self.go_next)
        nav.addWidget(b)
        cl.addLayout(nav)
        self.setCentralWidget(central)
        self._update_slider_label()

    def _build_shortcuts(self):
        def sc(keys, fn):
            for k in keys:
                s = QShortcut(QKeySequence(k), self)
                s.setContext(Qt.ShortcutContext.WindowShortcut)
                s.activated.connect(fn)

        sc(["Space", "Right"], self.go_next)
        sc(["Backspace", "Left"], self.go_prev)
        sc(["Down"], lambda: self._move_selection(1))
        sc(["Up"], lambda: self._move_selection(-1))
        sc(["PgDown"], lambda: self._move_selection(5))
        sc(["PgUp"], lambda: self._move_selection(-5))
        sc(["Delete", "D"], self.remove_selected)
        sc(["Shift+Delete", "X"], self.remove_current)
        sc(["A"], self.remove_all_matches)
        sc(["Return", "Enter", "M"], self.mark_done)
        sc([QKeySequence.StandardKey.Undo], self.undo_last)
        sc(["E"], lambda: self._reveal(current=False))
        sc(["Shift+E"], lambda: self._reveal(current=True))
        sc(["["], lambda: self.slider.setValue(self.slider.value() - 5))
        sc(["]"], lambda: self.slider.setValue(self.slider.value() + 5))
        sc(["F1", "H", "?"], self.show_help)

    # Library / indexing -------------------------------------------------------
    def choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "Choose your photo folder",
                                             self.settings.value("last_root", ""))
        if d:
            self.open_library(d, None, None, False)

    def open_library(self, root: str, db_path: Optional[str], holding: Optional[str], rescan: bool):
        from .actions import default_holding_dir
        self.root = os.path.normpath(os.path.abspath(root))
        self.settings.setValue("last_root", self.root)
        self.db = idx.Database(db_path or idx.default_db_path(self.root))
        self.holding = holding or default_holding_dir(self.root)
        self.remover = Remover(self.root, self.holding)
        self.undo = UndoStack()
        self.setWindowTitle(f"Photo Dedupe — {self.root}")
        self.start_index(rescan)

    def matching_settings(self):
        dlg = QDialog(self)
        dlg.setWindowTitle("Matching settings")
        form = QFormLayout(dlg)
        info = QLabel(
            "<b>Minimum confidence</b> (toolbar) filters matches instantly.<br><br>"
            "<b>Search depth</b> decides which pairs get a confidence score at all. "
            "Raise it to catch heavily edited or cropped copies (more weak candidates, "
            "slower comparison); lower it for a faster, stricter run. Changing it re-runs "
            "the comparison (files are not re-read)."
        )
        info.setWordWrap(True)
        info.setMinimumWidth(420)
        form.addRow(info)
        depth = QSpinBox()
        depth.setRange(4, MAX_MAX_DIST)
        depth.setValue(self.max_dist)
        depth.setSuffix(f"   (default {DEFAULT_MAX_DIST})")
        form.addRow("Search depth (max hash distance):", depth)
        conf = QSpinBox()
        conf.setRange(0, 100)
        conf.setSuffix(" %")
        conf.setValue(self.slider.value())
        form.addRow("Minimum confidence:", conf)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        rerun = bb.addButton("Apply && re-run matching", QDialogButtonBox.ButtonRole.AcceptRole)
        rerun.setDefault(True)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        form.addRow(bb)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self.slider.setValue(conf.value())
        self.max_dist = depth.value()
        self.settings.setValue("max_dist", self.max_dist)
        self.start_index(False, skip_scan=True)

    def start_index(self, rescan: bool, skip_scan: bool = False):
        if self.rows and 0 <= self.pos < len(self.rows):
            self.db.set_meta("last_path", self.rows[self.pos]["path"])
        self.prog = QProgressDialog("Starting…", "Cancel", 0, 0, self)
        self.prog.setWindowTitle("Indexing photos")
        self.prog.setWindowModality(Qt.WindowModality.WindowModal)
        self.prog.setMinimumDuration(0)
        self.prog.setMinimumWidth(520)
        self.worker = IndexWorker(self.root, self.db, self.holding, self.workers, rescan,
                                  self.max_dist, skip_scan)
        self.worker.progress.connect(self._on_index_progress)
        self.worker.finished_ok.connect(self._on_index_done)
        self.worker.failed.connect(self._on_index_failed)
        self.prog.canceled.connect(self.worker.cancel)
        self.worker.start()
        self.prog.show()

    def _on_index_progress(self, a, b, msg):
        self.prog.setMaximum(b)
        self.prog.setValue(a)
        self.prog.setLabelText(msg)

    def _on_index_failed(self, tb):
        self.prog.close()
        QMessageBox.critical(self, "Indexing failed", tb)

    def _on_index_done(self, rows, matcher, stats):
        self.prog.close()
        self.rows = rows
        self.matcher = matcher
        self.done = np.array([bool(r["done"]) for r in rows], dtype=bool)
        self.path_to_idx = {r["path"]: i for i, r in enumerate(rows)}
        errors = sum(1 for r in rows if r.get("error"))
        self.statusBar().showMessage(
            f"Indexed {len(rows):,} images ({stats.get('analysed', 0):,} newly analysed in "
            f"{stats.get('seconds', 0):.0f}s, {errors:,} unreadable). Found {stats.get('pairs', 0):,} candidate pairs.",
            15000,
        )
        last = self.db.get_meta("last_path")
        start = self.path_to_idx.get(last, 0) if last else 0
        if rows and self._eligible(start):
            self.show_index(start)
        else:
            self.pos = start - 1
            if not self._step(1):
                self.pos = -1
                self.show_index(-1)

    # Navigation -----------------------------------------------------------------
    @property
    def min_conf(self) -> int:
        return self.slider.value()

    def _eligible(self, i: int) -> bool:
        if i < 0 or i >= len(self.rows) or not self.matcher.active[i]:
            return False
        if self.chk_skip_done.isChecked() and self.done[i]:
            return False
        if self.chk_skip_unique.isChecked() and not self.matcher.has_matches(i, self.min_conf):
            return False
        return True

    def _step(self, direction: int) -> bool:
        if not self.rows:
            return False
        i = self.pos + direction
        while 0 <= i < len(self.rows):
            if self._eligible(i):
                self.show_index(i)
                return True
            i += direction
        self.statusBar().showMessage(
            "No more images with duplicates in this direction." if direction > 0
            else "Already at the first image.", 5000)
        return False

    def go_next(self):
        self._step(1)

    def go_prev(self):
        self._step(-1)

    def show_index(self, i: int, select_row: int = 0):
        self.pos = i
        if i < 0:
            self.left.view.path = None
            self.left.view.set_image(None, "No images with duplicates found.\n\nTry raising the sensitivity, "
                                           "or untick “Skip images with no duplicates”.")
            self.left.caption.setText("")
            self.cur_matches = []
            self.list.clear()
            self._match_selected(-1)
            self._update_status()
            return
        r = self.rows[i]
        self.db.set_meta("last_path", r["path"])
        self.left.view.path = r["path"]
        self.left.title.setText("CURRENT IMAGE" + ("   ✔ done" if self.done[i] else ""))
        self.left.caption.setText(self._caption(r))
        self._load_into(self.left.view, r)
        self._fill_matches(select_row)
        self._prefetch()
        self._update_status()

    def _prefetch(self):
        # warm the cache for the next image and its first match
        j = self.pos + 1
        n = 0
        while j < len(self.rows) and n < 2:
            if self._eligible(j):
                self.loader.request(self.rows[j]["path"], DISPLAY_SIDE)
                ms = self.matcher.matches(j, self.min_conf)
                if ms:
                    self.loader.request(self.rows[ms[0].idx]["path"], DISPLAY_SIDE)
                n += 1
            j += 1

    def _caption(self, r: dict) -> str:
        dims = f"{r['width']}×{r['height']}" if r.get("width") else "?"
        return f"<b>{os.path.basename(r['path'])}</b><br>{dims} · {human_size(r['size'])} · " \
               f"{r.get('format') or ''}<br><span style='color:#999'>{os.path.dirname(r['path'])}</span>"

    def _load_into(self, view: ImageView, r: dict):
        img = self.loader.get(r["path"], DISPLAY_SIDE)
        if img is None:
            view.set_image(None, "Loading…")
            self.loader.request(r["path"], DISPLAY_SIDE)
        elif img.isNull():
            view.set_image(None, "Can't preview this file\n" + (self.loader.error(r["path"]) or r.get("error") or ""))
        else:
            view.set_image(img)

    def _on_image_loaded(self, path: str, side: int):
        if side == DISPLAY_SIDE:
            for view in (self.left.view, self.right.view):
                if view.path == path:
                    i = self.path_to_idx.get(path)
                    if i is not None:
                        self._load_into(view, self.rows[i])
        else:
            img = self.loader.get(path, side)
            if img is None or img.isNull():
                return
            for row in range(self.list.count()):
                it = self.list.item(row)
                if it.data(Qt.ItemDataRole.UserRole + 1) == path:
                    it.setIcon(QIcon(QPixmap.fromImage(img)))

    # Match list & comparison -------------------------------------------------------
    def _fill_matches(self, select_row: int = 0):
        self.list.blockSignals(True)
        self.list.clear()
        self.cur_matches = self.matcher.matches(self.pos, self.min_conf) if self.pos >= 0 else []
        for m in self.cur_matches:
            r = self.rows[m.idx]
            dims = f"{r['width']}×{r['height']}" if r.get("width") else "?"
            extra = "" if m.orient == 0 else f" · {m.orient_name}"
            done = "  ✔" if self.done[m.idx] else ""
            it = QListWidgetItem(
                f"{os.path.basename(r['path'])}{done}\n{dims} · {human_size(r['size'])} · "
                f"{m.score:.0f}% · {m.confidence}{extra}"
            )
            it.setToolTip(r["path"])
            it.setData(Qt.ItemDataRole.UserRole + 1, r["path"])
            it.setForeground(QBrush(QColor(CONF_COLORS.get(m.confidence, "#ddd"))))
            thumb = self.loader.get(r["path"], THUMB_SIDE)
            if thumb is not None and not thumb.isNull():
                it.setIcon(QIcon(QPixmap.fromImage(thumb)))
            else:
                self.loader.request(r["path"], THUMB_SIDE)
            self.list.addItem(it)
        self.list.blockSignals(False)
        n = len(self.cur_matches)
        hidden = len(self.matcher.matches(self.pos, 0)) - n if self.pos >= 0 else 0
        more = f"  ·  {hidden} more below {self.min_conf}%" if hidden else ""
        self.list_title.setText((f"MATCHES ({n})" if n else f"MATCHES — none at ≥{self.min_conf}% confidence") + more)
        if n:
            self.list.setCurrentRow(max(0, min(select_row, n - 1)))
        else:
            self._match_selected(-1)

    def _move_selection(self, d: int):
        n = self.list.count()
        if n:
            self.list.setCurrentRow(max(0, min(n - 1, self.list.currentRow() + d)))

    def _selected_match(self) -> Optional[Match]:
        row = self.list.currentRow()
        return self.cur_matches[row] if 0 <= row < len(self.cur_matches) else None

    def _match_selected(self, row: int):
        m = self.cur_matches[row] if 0 <= row < len(self.cur_matches) else None
        if m is None:
            self.right.view.path = None
            self.right.view.set_image(None, "No match selected")
            self.right.caption.setText("")
            self.right.title.setText("SELECTED MATCH")
        else:
            r = self.rows[m.idx]
            self.right.view.path = r["path"]
            self.right.title.setText(f"SELECTED MATCH  {row + 1}/{len(self.cur_matches)}")
            self.right.caption.setText(self._caption(r))
            self._load_into(self.right.view, r)
            # preload the next match too
            if row + 1 < len(self.cur_matches):
                self.loader.request(self.rows[self.cur_matches[row + 1].idx]["path"], DISPLAY_SIDE)
        self._fill_comparison(m)

    def _fill_comparison(self, m: Optional[Match]):
        self.table.setRowCount(0)
        self.verdict.setText("")
        if self.pos < 0:
            return
        a = self.rows[self.pos]
        b = self.rows[m.idx] if m else None

        def row(label, va, vb, better: int = 0, note: str = ""):
            r = self.table.rowCount()
            self.table.insertRow(r)
            li = QTableWidgetItem(label)
            fnt = li.font()
            fnt.setBold(True)
            li.setFont(fnt)
            self.table.setItem(r, 0, li)
            ia = QTableWidgetItem(str(va))
            ib = QTableWidgetItem((str(vb) + (f"   ({note})" if note else "")) if b else "")
            ia.setToolTip(str(va))
            ib.setToolTip(ib.text())
            if better > 0:
                ia.setForeground(QBrush(GOOD))
                ib.setForeground(QBrush(BAD))
            elif better < 0:
                ia.setForeground(QBrush(BAD))
                ib.setForeground(QBrush(GOOD))
            elif b is not None and str(va) != str(vb):
                ib.setForeground(QBrush(QColor("#ffcc80")))
            self.table.setItem(r, 1, ia)
            self.table.setItem(r, 2, ib)

        def cmp(x, y):
            if x is None or y is None or x == y:
                return 0
            return 1 if x > y else -1

        if m:
            how = m.confidence + (f" — {m.orient_name}" if m.orient else "")
            cd = "" if m.cdist is None else f", colour Δ{m.cdist:.0f}"
            row("Confidence", "", f"{m.score:.0f}%  —  {how}",
                note=f"pHash Δ{m.pdist}, dHash Δ{m.ddist}{cd}" if not m.exact else "identical bytes")
        row("File name", os.path.basename(a["path"]), os.path.basename(b["path"]) if b else "")
        row("Folder", os.path.dirname(a["path"]), os.path.dirname(b["path"]) if b else "")

        pa = (a.get("width") or 0) * (a.get("height") or 0)
        pb = ((b.get("width") or 0) * (b.get("height") or 0)) if b else 0
        note = ""
        if b and pa and pb and pa != pb:
            note = f"{(pb / pa - 1) * 100:+.0f}% pixels"
        row("Dimensions",
            f"{a.get('width')}×{a.get('height')} ({pa / 1e6:.1f} MP)" if pa else "?",
            (f"{b.get('width')}×{b.get('height')} ({pb / 1e6:.1f} MP)" if pb else "?") if b else "",
            cmp(pa, pb) if b else 0, note)
        note = ""
        if b and a["size"] and b["size"] != a["size"]:
            note = f"{human_size(b['size'] - a['size']).lstrip('-')} " \
                   f"{'bigger' if b['size'] > a['size'] else 'smaller'}, {(b['size'] / a['size'] - 1) * 100:+.0f}%"
        row("File size", human_size(a["size"]), human_size(b["size"]) if b else "",
            cmp(a["size"], b["size"]) if b else 0, note)
        row("Format", a.get("format") or "?", (b.get("format") or "?") if b else "")
        row("Date taken", fmt_exif_date(a.get("date_taken")), fmt_exif_date(b.get("date_taken")) if b else "")
        row("Camera", a.get("camera") or "—", (b.get("camera") or "—") if b else "")
        row("EXIF metadata", "Yes" if a.get("has_exif") else "No",
            ("Yes" if b.get("has_exif") else "No") if b else "",
            cmp(a.get("has_exif") or 0, b.get("has_exif") or 0) if b else 0)
        row("GPS location", "Yes" if a.get("has_gps") else "No",
            ("Yes" if b.get("has_gps") else "No") if b else "",
            cmp(a.get("has_gps") or 0, b.get("has_gps") or 0) if b else 0)
        older = 0
        if b and a.get("mtime_ns") and b.get("mtime_ns") and abs(a["mtime_ns"] - b["mtime_ns"]) > 60e9:
            older = 1 if a["mtime_ns"] < b["mtime_ns"] else -1
        row("File modified", fmt_mtime(a.get("mtime_ns")), fmt_mtime(b.get("mtime_ns")) if b else "",
            older, "older is usually the original" if older else "")
        self.table.resizeRowsToContents()
        if b:
            self.verdict.setText(self._recommend(a, b, m, pa, pb))

    def _recommend(self, a, b, m, pa, pb) -> str:
        if m.exact:
            return "💡 <b>Identical files</b> — keeping either loses nothing. Keep the one in the better folder."
        reasons = []
        if pa and pb and abs(pa - pb) / max(pa, pb) > 0.03:
            better = "current" if pa > pb else "match"
            reasons.append("higher resolution")
        elif bool(a.get("has_exif")) != bool(b.get("has_exif")):
            better = "current" if a.get("has_exif") else "match"
            reasons.append("keeps original camera metadata")
        elif a["size"] and b["size"] and abs(a["size"] - b["size"]) / max(a["size"], b["size"]) > 0.05:
            better = "current" if a["size"] > b["size"] else "match"
            reasons.append("larger file (less compression)")
        else:
            better = "current" if (a.get("mtime_ns") or 0) <= (b.get("mtime_ns") or 0) else "match"
            reasons.append("older file, likely the original")
        caution = ""
        if m.score < 60 or m.color_differs:
            caution = "<br>⚠️ Weak match — could be a <i>similar</i> photo rather than a copy. Compare carefully."
        return f"💡 Suggest keeping the <b>{better}</b> image ({', '.join(reasons)}).{caution}"

    # Actions ---------------------------------------------------------------------
    def _remove_paths(self, idxs: List[int]) -> List[tuple]:
        moved = []
        for i in idxs:
            p = self.rows[i]["path"]
            try:
                dst = self.remover.remove(p)
            except Exception as e:
                QMessageBox.warning(self, "Couldn't remove file", f"{p}\n\n{e}")
                continue
            self.matcher.active[i] = False
            self.loader.forget(p)
            self.db.delete_paths([p])
            self.removed_count += 1
            self.removed_bytes += self.rows[i]["size"] or 0
            moved.append((i, p, dst))
        if moved:
            self.undo.push("remove", moved)
        return moved

    def remove_selected(self):
        m = self._selected_match()
        if not m:
            return
        row = self.list.currentRow()
        if self._remove_paths([m.idx]):
            self.statusBar().showMessage(f"Removed {os.path.basename(self.rows[m.idx]['path'])}  (Ctrl+Z to undo)", 5000)
            self._fill_matches(row)
            self._update_status()

    def remove_all_matches(self):
        if not self.cur_matches:
            return
        moved = self._remove_paths([m.idx for m in self.cur_matches])
        self.statusBar().showMessage(f"Removed {len(moved)} matches  (Ctrl+Z to undo)", 5000)
        self._fill_matches(0)
        self._update_status()

    def remove_current(self):
        if self.pos < 0 or not self.matcher.active[self.pos]:
            return
        i = self.pos
        if self._remove_paths([i]):
            self.statusBar().showMessage(f"Removed {os.path.basename(self.rows[i]['path'])}  (Ctrl+Z to undo)", 5000)
            if not self._step(1):
                self.pos = i
                if not self._step(-1):
                    self.show_index(-1)

    def mark_done(self):
        if self.pos < 0:
            return
        group = [self.pos] + [m.idx for m in self.cur_matches]
        prev = [(i, bool(self.done[i])) for i in group]
        for i in group:
            self.done[i] = True
        self.db.set_done([self.rows[i]["path"] for i in group], True)
        self.undo.push("done", prev)
        if not self._step(1):
            self.show_index(self.pos, self.list.currentRow())

    def undo_last(self):
        item = self.undo.pop()
        if not item:
            self.statusBar().showMessage("Nothing to undo.", 3000)
            return
        kind, payload = item
        target = None
        if kind == "remove":
            restored = []
            for i, src, dst in reversed(payload):
                try:
                    self.remover.restore(src, dst)
                except Exception as e:
                    QMessageBox.warning(self, "Couldn't restore file", f"{src}\n\n{e}")
                    continue
                self.matcher.active[i] = True
                self.db.upsert_many([{k: self.rows[i].get(k) for k in idx.COLUMNS}])
                self.db.set_done([src], bool(self.done[i]))
                self.removed_count -= 1
                self.removed_bytes -= self.rows[i]["size"] or 0
                restored.append(i)
            if restored:
                target = restored[-1]
            msg = f"Restored {len(restored)} file(s)."
        else:
            for i, was in payload:
                self.done[i] = was
                self.db.set_done([self.rows[i]["path"]], was)
            target = payload[0][0]
            msg = "Un-marked done."
        self.statusBar().showMessage(msg, 4000)
        # go back to where the action happened
        if target is not None and self.pos != target and not any(m.idx == target for m in self.cur_matches):
            self.show_index(target)
        else:
            sel = 0
            self._fill_matches(sel)
            if target is not None:
                for k, m in enumerate(self.cur_matches):
                    if m.idx == target:
                        self.list.setCurrentRow(k)
            self._update_status()

    def _reveal(self, current: bool):
        if current and self.pos >= 0:
            reveal_in_file_manager(self.rows[self.pos]["path"])
        elif not current:
            m = self._selected_match()
            if m:
                reveal_in_file_manager(self.rows[m.idx]["path"])

    # Prefs / status ------------------------------------------------------------------
    def _update_slider_label(self):
        t = self.slider.value()
        desc = ("exact only" if t >= 100 else "near-identical" if t >= 90 else "strict" if t >= 70
                else "balanced" if t >= 45 else "thorough" if t >= 25 else "everything")
        self.slider_label.setText(f" ≥ {t}%  ({desc})")

    def _threshold_changed(self, v):
        self.settings.setValue("min_confidence", v)
        self._update_slider_label()
        if self.matcher is not None and self.pos >= 0:
            self._fill_matches(0)
            self._update_status()

    def _prefs_changed(self):
        self.settings.setValue("skip_unique", "true" if self.chk_skip_unique.isChecked() else "false")
        self.settings.setValue("skip_done", "true" if self.chk_skip_done.isChecked() else "false")
        self._update_status()

    def _update_status(self):
        if self.matcher is None:
            return
        n = len(self.rows)
        t = self.min_conf
        remaining = sum(
            1 for i in range(n)
            if self.matcher.active[i] and not self.done[i] and self.matcher.has_matches(i, t)
        )
        done = int(self.done[self.matcher.active].sum()) if n else 0
        here = f"Image {self.pos + 1:,} of {n:,}" if self.pos >= 0 else f"{n:,} images"
        self.pos_label.setText(
            f"{here}   ·   {remaining:,} images still have duplicates   ·   {done:,} marked done   ·   "
            f"removed this session: {self.removed_count:,} ({human_size(self.removed_bytes)})"
        )

    def show_help(self):
        QMessageBox.information(self, "Photo Dedupe — help", HELP_TEXT.format(holding=self.holding))

    def closeEvent(self, e):
        if self.rows and 0 <= self.pos < len(self.rows):
            self.db.set_meta("last_path", self.rows[self.pos]["path"])
        super().closeEvent(e)


def apply_dark_theme(app: QApplication):
    app.setStyle(QStyleFactory.create("Fusion"))
    p = QPalette()
    base, alt, text = QColor(37, 37, 38), QColor(45, 45, 48), QColor(230, 230, 230)
    p.setColor(QPalette.ColorRole.Window, alt)
    p.setColor(QPalette.ColorRole.WindowText, text)
    p.setColor(QPalette.ColorRole.Base, base)
    p.setColor(QPalette.ColorRole.AlternateBase, alt)
    p.setColor(QPalette.ColorRole.ToolTipBase, base)
    p.setColor(QPalette.ColorRole.ToolTipText, text)
    p.setColor(QPalette.ColorRole.Text, text)
    p.setColor(QPalette.ColorRole.Button, alt)
    p.setColor(QPalette.ColorRole.ButtonText, text)
    p.setColor(QPalette.ColorRole.Highlight, QColor(52, 101, 164))
    p.setColor(QPalette.ColorRole.HighlightedText, QColor(255, 255, 255))
    p.setColor(QPalette.ColorRole.PlaceholderText, QColor(140, 140, 140))
    app.setPalette(p)


def run_gui(root: Optional[str], db_path, holding, workers, rescan,
            min_confidence=None, max_dist=None) -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Photo Dedupe")
    QCoreApplication.setOrganizationName(QCoreApplication.organizationName() or "photo-dedupe")
    apply_dark_theme(app)
    if not root:
        s = QSettings()
        root = QFileDialog.getExistingDirectory(None, "Choose your photo folder", s.value("last_root", ""))
        if not root:
            return 0
    w = MainWindow(root, db_path, holding, workers, rescan, min_confidence, max_dist)
    w.show()
    return app.exec()
