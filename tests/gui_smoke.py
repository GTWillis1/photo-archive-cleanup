"""Drive the GUI with real key presses against a test library.

    python tests/gui_smoke.py <library_dir> <screenshot_dir>
"""
import os
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from PySide6.QtCore import QCoreApplication, QSettings, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

QCoreApplication.setOrganizationName("photo-dedupe-test")  # keeps the real app's settings untouched
QCoreApplication.setApplicationName("photo-dedupe-test")
from photodedupe.gui import MainWindow, apply_dark_theme  # noqa: E402


def main():
    lib, shots = sys.argv[1], sys.argv[2]
    os.makedirs(shots, exist_ok=True)
    work = tempfile.mkdtemp()
    lib_copy = os.path.join(work, "library")
    shutil.copytree(lib, lib_copy)
    QSettings().clear()  # test-only scope, see setOrganizationName above

    app = QApplication(sys.argv)
    apply_dark_theme(app)
    w = MainWindow(lib_copy, os.path.join(work, "idx.sqlite"), None, None, False, 50, 16)
    w.resize(1700, 950)
    w.show()
    w.activateWindow()
    w.raise_()


    def pump(ms):
        # QTest.qWait holds the GIL in PySide6, starving worker threads; sleep instead
        end = time.time() + ms / 1000
        while time.time() < end:
            app.processEvents()
            time.sleep(0.01)

    def wait_until(cond, ms=60000):
        end = time.time() + ms / 1000
        while not cond() and time.time() < end:
            pump(50)
        assert cond(), "timed out"


    def key(k, mod=Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(w, k, mod)
        pump(80)


    def settle():
        wait_until(lambda: w.left.view._img is not None or "Can't" in w.left.view._msg)
        if w.cur_matches:
            wait_until(lambda: w.right.view._img is not None or "Can't" in w.right.view._msg)
        pump(300)


    def files():
        return sum(len(fs) for d, _ds, fs in os.walk(lib_copy) if "_removed_duplicates" not in d)


    wait_until(lambda: w.matcher is not None)
    w.activateWindow()
    wait_until(lambda: QApplication.activeWindow() is w, 5000)
    settle()
    print("start:", os.path.basename(w.rows[w.pos]["path"]), "matches:", len(w.cur_matches))
    w.grab().save(os.path.join(shots, "1_start.png"))

    start_pos = w.pos
    key(Qt.Key.Key_Space)
    settle()
    assert w.pos > start_pos, "space did not advance"
    key(Qt.Key.Key_Backspace)
    settle()
    assert w.pos == start_pos, "backspace did not go back"

    key(Qt.Key.Key_Down)
    key(Qt.Key.Key_Down)
    assert w.list.currentRow() == 2, w.list.currentRow()
    key(Qt.Key.Key_Up)
    assert w.list.currentRow() == 1
    settle()
    w.grab().save(os.path.join(shots, "2_selected.png"))

    n0, nm0 = files(), len(w.cur_matches)
    victim = w.rows[w.cur_matches[1].idx]["path"]
    key(Qt.Key.Key_Delete)
    assert not os.path.exists(victim) and files() == n0 - 1 and len(w.cur_matches) == nm0 - 1
    held = os.path.join(lib_copy, "_removed_duplicates", os.path.relpath(victim, lib_copy))
    assert os.path.exists(held), held
    print("delete: moved to holding folder ok")
    key(Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert os.path.exists(victim) and files() == n0 and len(w.cur_matches) == nm0
    print("undo: restored ok")

    # confidence filter
    key(Qt.Key.Key_BracketRight)
    assert w.slider.value() == 55
    w.slider.setValue(95)
    pump(100)
    n95 = len(w.cur_matches)
    w.slider.setValue(30)
    pump(100)
    n30 = len(w.cur_matches)
    assert n95 <= nm0 <= n30, (n95, nm0, n30)
    print(f"confidence filter: >=95% {n95} matches, >=50% {nm0}, >=30% {n30}")
    w.slider.setValue(50)
    pump(100)

    # remove all matches, then undo
    cur = w.rows[w.pos]["path"]
    key(Qt.Key.Key_A)
    assert files() == n0 - nm0 and os.path.exists(cur) and not w.cur_matches
    w.grab().save(os.path.join(shots, "3_all_removed.png"))
    key(Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert files() == n0 and len(w.cur_matches) == nm0
    print("remove-all + undo ok")

    # mark done -> advances and the group is skipped
    group = {w.pos} | {m.idx for m in w.cur_matches}
    key(Qt.Key.Key_Return)
    settle()
    assert w.pos not in group and all(w.done[i] for i in group)
    key(Qt.Key.Key_Backspace)
    settle()
    assert w.pos not in group, "done images should be skipped"
    print("mark done ok")

    # remove current
    p = w.rows[w.pos]["path"]
    key(Qt.Key.Key_X)
    settle()
    assert not os.path.exists(p)
    print("remove current ok")

    # a rotated match, for the screenshot
    for i, r in enumerate(w.rows):
        if "_rot90" in r["path"] and w.matcher.active[i]:
            w.show_index(i)
            break
    settle()
    w.grab().save(os.path.join(shots, "4_rotated.png"))
    print("log:", open(os.path.join(lib_copy, "_removed_duplicates", "removal_log.csv")).read().count("\n") - 1, "entries")
    print("ALL GUI CHECKS PASSED")


if __name__ == "__main__":  # required: indexing uses worker processes
    main()
