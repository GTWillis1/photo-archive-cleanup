"""Drive video review and playback with real key presses.

    python tests/gui_video_smoke.py <photo_library> <video_library> <screenshot_dir>
"""
import glob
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
    photos, videos, shots = sys.argv[1:4]
    os.makedirs(shots, exist_ok=True)
    work = tempfile.mkdtemp()
    lib = os.path.join(work, "library")
    os.makedirs(lib)
    for f in sorted(glob.glob(photos + "/originals/Big_Sur*"))[:4] + sorted(glob.glob(photos + "/copies/exact/Big_Sur*"))[:4]:
        shutil.copyfile(f, os.path.join(lib, os.path.basename(f)))
    for f in glob.glob(videos + "/s0__*") + glob.glob(videos + "/s1__orig.mp4") + glob.glob(videos + "/broken*"):
        shutil.copyfile(f, os.path.join(lib, os.path.basename(f)))
    QSettings().clear()
    app = QApplication(sys.argv)
    apply_dark_theme(app)
    w = MainWindow(lib, os.path.join(work, "idx.sqlite"), None, None, False, 50, 16)
    w.bar.sound.setCurrentIndex(2)  # silent
    asked = []
    w._confirm = lambda title, text: asked.append(title) or False
    w.show()

    def pump(ms):
        end = time.time() + ms / 1000
        while time.time() < end:
            app.processEvents()
            time.sleep(0.005)

    def wait_until(cond, what, s=20):
        end = time.time() + s
        while not cond() and time.time() < end:
            pump(20)
        assert cond(), "timed out: " + what

    def key(k, mod=Qt.KeyboardModifier.NoModifier):
        w.activateWindow()  # headless windows lose focus when a dialog closes
        pump(20)
        QTest.keyClick(w, k, mod)
        pump(60)

    def undo():
        key(Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)

    def ready():
        w.matcher = None
        return lambda: w.matcher is not None

    def go(name):
        w.show_index(w.path_to_idx[os.path.join(lib, name)])

    def select(name):
        for k, m in enumerate(w.cur_matches):
            if os.path.basename(w.rows[m.idx]["path"]) == name:
                w.list.setCurrentRow(k)
                return m
        raise AssertionError(f"{name} not matched")

    def switch(kind):
        done = ready()
        w.media_box.setCurrentIndex(w.media_box.findData(kind))
        wait_until(done, "switch to " + kind, 60)

    L, R = w.left.media, w.right.media
    wait_until(lambda: w.matcher is not None, "photo index")
    w.activateWindow()
    wait_until(lambda: QApplication.activeWindow() is w, "activation")
    assert len(w.rows) == 8 and not w.bar.isVisible()
    first_photo = w.rows[w.pos]["path"]
    switch("videos")
    assert len(w.rows) == 26 and w.bar.isVisible() and all(r["kind"] == "video" for r in w.rows), len(w.rows)
    print("photos first, videos scanned on demand: ok")

    go("s0__orig.mp4")
    m = select("s0__trim-mid.mp4")
    assert m.confidence == "Trimmed clip" and abs(m.video.offset + 7.37) < 0.2, (m.confidence, m.video)
    wait_until(lambda: w.left.view._img and w.right.view._img, "stills")
    w.grab().save(os.path.join(shots, "v1_trimmed.png"))
    key(Qt.Key.Key_P)
    wait_until(lambda: L.playing and R.playing, "both playing")
    pump(3000)
    drift = (L.position - R.position) - 7.37
    assert L.position > 8.5 and abs(drift) < 0.3, (L.position, R.position)
    for side, v in (("left", L), ("right", R)):
        v.video.videoSink().videoFrame().toImage().save(os.path.join(shots, f"v2_{side}.png"))
    print(f"trimmed clip plays in step with the original (off by {drift:+.2f}s): ok")
    w.bar.seek(2.0)  # before the clip begins: only the original plays
    pump(1200)
    assert L.playing and not R.playing and L.position > 2.2
    w.bar.seek(6.6)
    wait_until(lambda: R.playing, "clip joining in", 5)
    pump(1500)
    assert abs((L.position - R.position) - 7.37) < 0.3, (L.position, R.position)
    print("clip waits for its place in the original: ok")
    key(Qt.Key.Key_P)
    assert not w.bar.running and not L.playing and not R.playing
    t = w.bar.time
    key(Qt.Key.Key_Period)
    assert abs(w.bar.time - t - 5) < 0.01
    print("pause and skip: ok")

    # every format has to actually play
    bad = []
    for k in range(len(w.cur_matches)):
        w.list.setCurrentRow(k)
        name = os.path.basename(w.rows[w.cur_matches[k].idx]["path"])
        w.bar.toggle()
        end = time.time() + 6
        while (not R.playing or R.position < w.bar.start + w.bar.offset + 0.2
               or R.video.videoSink().videoFrame().size().isEmpty()) and time.time() < end:
            pump(20)
        if not R.playing or R.video.videoSink().videoFrame().size().isEmpty():
            bad.append(name)
        w.bar.toggle()
    print(f"in-app playback: {len(w.cur_matches) - len(bad)}/{len(w.cur_matches)} formats play; not: {bad or 'none'}")
    assert not bad

    # removing a file while it plays
    m = select("s0__full.wmv")
    victim = w.rows[m.idx]["path"]
    key(Qt.Key.Key_P)
    wait_until(lambda: R.playing, "playing")
    key(Qt.Key.Key_Delete)
    assert not os.path.exists(victim) and R.path != victim
    undo()
    assert os.path.exists(victim) and select("s0__full.wmv")
    print("remove while playing, undo: ok")

    go("s0__trim-mid.mp4")
    n = len(os.listdir(lib))
    key(Qt.Key.Key_A)
    assert asked and len(os.listdir(lib)) == n
    print("asks before removing longer versions: ok")

    # undo must survive list rebuilds
    go("s0__orig.mp4")
    m = select("s0__full.flv")
    victim = w.rows[m.idx]["path"]
    row = dict(w.rows[m.idx])
    key(Qt.Key.Key_D)
    switch("photos")
    assert w.rows[w.pos]["path"] == first_photo, "photo position not remembered"
    undo()
    assert os.path.exists(victim)
    switch("videos")
    assert w.rows[w.path_to_idx[victim]]["vfp"] == row["vfp"]
    assert os.path.basename(w.rows[w.pos]["path"]) == "s0__orig.mp4", "video position not remembered"
    m = select("s0__full.flv")
    key(Qt.Key.Key_D)
    done = ready()
    w.start_index(False)
    wait_until(done, "rescan")
    assert victim not in w.path_to_idx
    done = ready()
    undo()
    wait_until(done, "rebuild after undo")
    assert os.path.exists(victim) and w.rows[w.path_to_idx[victim]]["vfp"] == row["vfp"]
    print("undo after switching media and after a rescan: ok")

    switch("both")
    assert len(w.rows) == 34
    for i, r in enumerate(w.rows):
        assert all(w.rows[x.idx]["kind"] == r["kind"] for x in w.matcher.pairs.get(i, ()))
    print("both: ok")
    w.close()
    print("ALL VIDEO GUI CHECKS PASSED")


if __name__ == "__main__":  # required: indexing uses worker processes
    main()
