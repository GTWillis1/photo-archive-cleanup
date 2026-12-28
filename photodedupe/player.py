"""In-app video playback: a pane that shows a still or a video, and synced controls."""
from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QElapsedTimer, Qt, QTimer, QUrl, Signal
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPushButton, QSlider, QStackedWidget, QStyle, QWidget


def fmt_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "—"
    s = max(0.0, seconds)
    h, m = int(s // 3600), int(s // 60) % 60
    return f"{h}:{m:02d}:{s % 60:04.1f}" if h else f"{m}:{s % 60:04.1f}"


class _VideoWidget(QVideoWidget):
    double_clicked = Signal()

    def mouseDoubleClickEvent(self, e):
        self.double_clicked.emit()


class MediaView(QStackedWidget):
    """Shows the still view, and swaps in a player once a video is started.

    The player only opens the file while it's in use, so browsing stays quick
    and files aren't locked on Windows.
    """
    failed = Signal(str)

    def __init__(self, still: QWidget):
        super().__init__()
        self.still = still
        self.addWidget(still)
        self.video = _VideoWidget()
        self.addWidget(self.video)
        self.audio = QAudioOutput(self)
        self.player = QMediaPlayer(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.mediaStatusChanged.connect(self._status_changed)
        self.player.errorOccurred.connect(self._error)
        self.path: Optional[str] = None
        self.ready = False
        self._want: Optional[tuple] = None  # (position in s, playing), applied when loaded

    def unload(self) -> None:
        self._want, self.ready = None, False
        if self.path:
            self.path = None
            self.player.stop()
            self.player.setSource(QUrl())
        self.setCurrentWidget(self.still)

    def show_at(self, path: str, seconds: float, playing: bool) -> None:
        self._want = (max(0.0, seconds), playing)
        if self.path != path:
            self.ready = False
            self.path = path
            self.player.setSource(QUrl.fromLocalFile(path))
        if self.ready:
            self._apply()

    def _apply(self) -> None:
        if not self._want:
            return
        at, playing = self._want
        self._want = None
        self.setCurrentWidget(self.video)
        ms = int(at * 1000)
        if abs(self.player.position() - ms) > 40:
            self.player.setPosition(ms)
        self.player.play() if playing else self.player.pause()

    def _status_changed(self, status) -> None:
        s = QMediaPlayer.MediaStatus
        if self.path and not self.ready and status in (s.LoadedMedia, s.BufferedMedia, s.BufferingMedia):
            self.ready = True
            self._apply()

    def _error(self, error, text) -> None:
        if self.path and error != QMediaPlayer.Error.NoError:
            self.unload()
            self.failed.emit(text)

    @property
    def position(self) -> float:
        return self.player.position() / 1000

    @property
    def playing(self) -> bool:
        return self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState


class PlaybackBar(QWidget):
    """Plays the current video and the match together, lined up on shared footage.

    The timeline is the current video's time. `offset` converts it to the
    match's time, so a trimmed clip starts when the longer video reaches it.
    """
    message = Signal(str)

    def __init__(self, left: MediaView, right: MediaView):
        super().__init__()
        self.left, self.right = left, right
        self.a: Optional[tuple] = None  # (path, duration)
        self.b: Optional[tuple] = None
        self.offset, self.start = 0.0, 0.0
        self.time = 0.0
        self.running = False
        self.broken = set()
        self._clock = QElapsedTimer()
        self._corrected = QElapsedTimer()
        self._corrected.start()
        for v in (left, right):
            v.failed.connect(lambda text, v=v: self._failed(v, text))

        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 2, 4, 2)
        self.play_btn = QPushButton()
        self.play_btn.setMinimumWidth(130)
        self.play_btn.clicked.connect(self.toggle)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setToolTip("Time in the current video. The match follows, lined up on the shared footage.")
        self.slider.sliderMoved.connect(lambda ms: self.seek(ms / 1000))
        self.slider.actionTriggered.connect(self._slider_action)
        self.label = QLabel()
        self.label.setMinimumWidth(250)
        self.sound = QComboBox()
        self.sound.addItems(["Sound: current", "Sound: match", "Sound: off"])
        self.sound.setToolTip("Which video you hear  [S]")
        self.sound.currentIndexChanged.connect(self._apply_sound)
        for w in (self.play_btn, self.slider, self.sound):
            w.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        lay.addWidget(self.play_btn)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.label)
        lay.addWidget(self.sound)
        self.timer = QTimer(self)
        self.timer.setInterval(100)
        self.timer.timeout.connect(self._tick)
        self._apply_sound()
        self._refresh()

    # what to play ------------------------------------------------------------
    def set_media(self, a: Optional[tuple], b: Optional[tuple], offset: float, start: float) -> None:
        """a, b: (path, duration) or None. Stops playback and releases both files."""
        self.release()
        self.a, self.b, self.offset, self.start = a, b, offset, max(0.0, start)
        self.time = self.start
        lo, hi = self._range()
        self.slider.setRange(int(lo * 1000), int(hi * 1000))
        self._refresh()

    def release(self) -> None:
        self._set_running(False)
        self.broken.clear()
        self.left.unload()
        self.right.unload()

    def _range(self) -> tuple:
        lo, hi = 0.0, (self.a[1] or 0.0) if self.a else 0.0
        if self.b:  # include parts of the match before/after the current video
            lo, hi = min(lo, -self.offset), max(hi, (self.b[1] or 0.0) - self.offset)
        return lo, hi

    def _sides(self):
        for view, item, off in ((self.left, self.a, 0.0), (self.right, self.b, self.offset)):
            if item and view not in self.broken:
                yield view, item, self.time + off

    # controls ----------------------------------------------------------------
    def toggle(self) -> None:
        if not self.a:
            return
        if not self.running and self.time >= self._range()[1] - 0.15:
            self.time = self._range()[0]
        self._set_running(not self.running)
        self._sync(force=True)

    def seek(self, t: float) -> None:
        if self.a:
            lo, hi = self._range()
            self.time = max(lo, min(hi, t))
            self._sync(force=True)

    def skip(self, seconds: float) -> None:
        self.seek(self.time + seconds)

    def next_sound(self) -> None:
        self.sound.setCurrentIndex((self.sound.currentIndex() + 1) % 3)

    def _slider_action(self, action) -> None:
        if action != QSlider.SliderAction.SliderMove.value:  # clicks beside the handle
            self.seek(self.slider.sliderPosition() / 1000)

    def _apply_sound(self) -> None:
        i = self.sound.currentIndex()
        self.left.audio.setMuted(i != 0)
        self.right.audio.setMuted(i != 1)

    def _set_running(self, on: bool) -> None:
        self.running = on
        if on:
            self._clock.start()
            self.timer.start()
        else:
            self.timer.stop()
        self._refresh()

    # keeping both in step ----------------------------------------------------
    def _sync(self, force: bool = False) -> None:
        for view, (path, duration), t in self._sides():
            inside = -0.05 <= t < (duration or 0) - 0.05
            shown = max(0.0, min(t, (duration or 0) - 0.1))
            if force or view.path != path:
                view.show_at(path, shown, self.running and inside)
            elif view.ready and self.running and inside != view.playing:
                view.show_at(path, shown, inside)
        self._refresh()

    def _tick(self) -> None:
        dt = self._clock.restart() / 1000
        sides = [(v, i, t) for v, i, t in self._sides()]
        if any(not v.ready for v, _, _ in sides):
            return  # still opening
        # follow a video that's actually playing, so a slow decoder isn't outrun
        lead = next(((v, t) for v, _, t in sides if v.playing), None)
        if lead:
            self.time += max(0.0, min(0.5, lead[0].position - lead[1]))
        else:
            self.time += dt
        if self.time >= self._range()[1] - 0.05:
            self._set_running(False)
            self._sync(force=True)
            return
        self._sync()
        both = [(v, t) for v, _, t in self._sides() if v.playing]
        if len(both) == 2 and self._corrected.elapsed() > 1500:
            (v1, t1), (v2, t2) = both
            if abs((v2.position - t2) - (v1.position - t1)) > 0.2:
                v2.player.setPosition(int((v1.position - t1 + t2) * 1000))
                self._corrected.restart()

    def _failed(self, view: MediaView, text: str) -> None:
        self.broken.add(view)
        if len(self.broken) >= (2 if self.b else 1):
            self._set_running(False)
        self.message.emit(f"Can't play this video here ({text}). Double-click it to open your usual player.")

    def _refresh(self) -> None:
        self.setEnabled(self.a is not None)
        self.play_btn.setText(("Pause" if self.running else "Play both" if self.b else "Play") + "  [P]")
        icon = QStyle.StandardPixmap.SP_MediaPause if self.running else QStyle.StandardPixmap.SP_MediaPlay
        self.play_btn.setIcon(self.style().standardIcon(icon))
        if not self.slider.isSliderDown():
            self.slider.setValue(int(self.time * 1000))
        if not self.a:
            self.label.setText("")
            return

        def side(item, t):
            d = item[1] or 0.0
            return f"{fmt_time(min(max(t, 0.0), d))} / {fmt_time(d)}"
        text = side(self.a, self.time)
        if self.b:
            text += "    match " + side(self.b, self.time + self.offset)
        self.label.setText(text)
