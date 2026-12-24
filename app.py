import argparse
import json
import os
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QUrl, QLockFile, QPointF, QRectF, QEasingCurve, QParallelAnimationGroup, QPropertyAnimation, QVariantAnimation
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QIcon, QImage, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer, QVideoSink, QMediaMetaData
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QCheckBox, QDoubleSpinBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QMainWindow, QPushButton, QSizeGrip, QSlider, QToolButton, QVBoxLayout, QWidget

from bridge import Bridge, PORT, activate_existing
from sync import finite, palette, target_ms, recovery_due
from updater import Updater
from audio_ready import AudioReady

VERSION = '1.7.13'
SESSION_TIMEOUT = 10.0

ROOT = Path(__file__).resolve().parent
MAC = sys.platform == 'darwin'
WINDOWS = sys.platform == 'win32'


def data_dir():
    if WINDOWS:
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home()/'AppData/Local')))/'Eclipse Video'
    if MAC:
        return Path.home()/'Library/Application Support/Eclipse Video'
    return Path(os.environ.get('XDG_DATA_HOME', str(Path.home()/'.local/share')))/'Eclipse Video'


DATA = data_dir()
SETTINGS = DATA / 'settings.json'
UPDATES = DATA / 'updates'


class Canvas(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.image = QImage()
        self.colors = palette({})
        self.setMinimumSize(120, 68)
        self.setAcceptDrops(True)
        self.open_file = None
        self.hover = False
        self.error = ''
        self.zoom = 1.0
        self.pan = QPointF(0, 0)
        self.dragging = None
        self.badge_until = 0.0

    def fit_rect(self):
        if self.image.isNull():
            return QRectF()
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        w, h = size.width()*self.zoom, size.height()*self.zoom
        center = QPointF(self.width()/2, self.height()/2)+self.pan
        return QRectF(center.x()-w/2, center.y()-h/2, w, h)

    def clamp_pan(self):
        if self.image.isNull() or self.zoom <= 1:
            self.pan = QPointF(0, 0)
            return
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        limit_x = max(0, (size.width()*self.zoom-self.width())/2)
        limit_y = max(0, (size.height()*self.zoom-self.height())/2)
        self.pan = QPointF(min(limit_x, max(-limit_x, self.pan.x())), min(limit_y, max(-limit_y, self.pan.y())))

    def set_zoom(self, zoom, anchor=None):
        zoom = min(8.0, max(1.0, zoom))
        if self.image.isNull():
            zoom = 1.0
        if anchor is None:
            anchor = QPointF(self.width()/2, self.height()/2)
        center = QPointF(self.width()/2, self.height()/2)
        ratio = zoom/self.zoom
        self.pan = anchor-(anchor-center-self.pan)*ratio-center
        self.zoom = zoom
        self.clamp_pan()
        self.badge_until = time.perf_counter()+1.2
        self.setCursor(Qt.CursorShape.OpenHandCursor if self.zoom > 1 else Qt.CursorShape.ArrowCursor)
        self.update()
        QTimer.singleShot(1300, self.update)

    def reset_zoom(self):
        self.set_zoom(1.0)

    def wheelEvent(self, event):
        if self.image.isNull():
            return super().wheelEvent(event)
        steps = event.angleDelta().y()/120
        if steps:
            self.set_zoom(self.zoom*(1.2**steps), event.position())
        event.accept()

    def mousePressEvent(self, event):
        if self.zoom > 1 and event.button() in (Qt.MouseButton.LeftButton, Qt.MouseButton.MiddleButton):
            self.dragging = (event.position(), QPointF(self.pan))
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.dragging:
            start, pan = self.dragging
            self.pan = pan+(event.position()-start)
            self.clamp_pan()
            self.update()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self.dragging:
            self.dragging = None
            self.setCursor(Qt.CursorShape.OpenHandCursor if self.zoom > 1 else Qt.CursorShape.ArrowCursor)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.zoom > 1:
            self.reset_zoom()
        elif not self.image.isNull():
            self.set_zoom(2.0, event.position())
        event.accept()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.clamp_pan()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 6, 6)
        p.setClipPath(clip)
        colors = self.colors['Bg']
        if self.image.isNull():
            gradient = QLinearGradient(0, 0, 0, self.height())
            gradient.setColorAt(0, QColor(colors[0]))
            gradient.setColorAt(1, QColor(colors[-1]))
            p.fillRect(self.rect(), gradient)
            color = QColor(self.colors['Txt'][0])
            color.setAlpha(210 if self.hover else 150)
            p.setPen(color)
            p.setFont(QFont('Roboto Mono', 12))
            p.drawText(self.rect().adjusted(0, -12, 0, -12), Qt.AlignmentFlag.AlignCenter, 'Drop a video here')
            color.setAlpha(110)
            p.setPen(color)
            p.setFont(QFont('Roboto Mono', 10))
            p.drawText(self.rect().adjusted(0, 14, 0, 14), Qt.AlignmentFlag.AlignCenter, 'or use OPEN VIDEO  ·  mp4, mov, mkv, webm')
            p.setPen(Qt.PenStyle.NoPen)
            for row in range(10):
                for col in range(13):
                    strength = max(0, 1-((col/13)**2+(row/10)**2)**.5)
                    color.setAlpha(int(24*strength))
                    p.setBrush(color)
                    r = 1+1.7*strength
                    p.drawEllipse(QRectF(self.width()-20-col*11-(row%2)*5, self.height()-20-row*10, r*2, r*2))
        else:
            p.fillRect(self.rect(), QColor(colors[-1]).darker(260))
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            target = self.fit_rect()
            visible = target.intersected(QRectF(self.rect()))
            if not visible.isEmpty():
                scale = self.image.width()/target.width()
                source = QRectF((visible.x()-target.x())*scale, (visible.y()-target.y())*scale, visible.width()*scale, visible.height()*scale)
                p.drawImage(visible, self.image, source)
            if self.zoom > 1.001 or time.perf_counter() < self.badge_until:
                text = f'{round(self.zoom*100)}%'
                p.setFont(QFont('Roboto Mono', 9))
                badge = QRectF(self.width()-10-(len(text)*8+14), 10, len(text)*8+14, 20)
                p.setPen(Qt.PenStyle.NoPen)
                back = QColor(colors[-1]).darker(180)
                back.setAlpha(200)
                p.setBrush(back)
                p.drawRoundedRect(badge, 4, 4)
                p.setPen(QColor(self.colors['Txt'][0]))
                p.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
        if self.error:
            color = QColor('#ffa69b')
            p.setPen(color)
            p.setFont(QFont('Roboto Mono', 10))
            p.drawText(self.rect().adjusted(12, 0, -12, -10), Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter, self.error)
        p.setClipping(False)
        stroke = QColor(self.colors['Strk'][0])
        if self.hover:
            stroke = QColor(self.colors['MenuSel'][0])
        p.setPen(QPen(stroke, 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 6, 6)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and any(url.isLocalFile() for url in event.mimeData().urls()):
            self.hover = True
            self.update()
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        self.hover = False
        self.update()

    def dropEvent(self, event):
        self.hover = False
        self.update()
        for url in event.mimeData().urls():
            if url.isLocalFile() and self.open_file:
                self.open_file(url.toLocalFile())
                event.acceptProposedAction()
                break


class Title(QWidget):
    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window().windowHandle().startSystemMove()

    def mouseDoubleClickEvent(self, event):
        w = self.window()
        w.showNormal() if w.isMaximized() else w.showMaximized()


class Edge(QWidget):
    CURSORS = {
        Qt.Edge.LeftEdge: Qt.CursorShape.SizeHorCursor,
        Qt.Edge.RightEdge: Qt.CursorShape.SizeHorCursor,
        Qt.Edge.TopEdge: Qt.CursorShape.SizeVerCursor,
        Qt.Edge.BottomEdge: Qt.CursorShape.SizeVerCursor,
        Qt.Edge.TopEdge | Qt.Edge.LeftEdge: Qt.CursorShape.SizeFDiagCursor,
        Qt.Edge.BottomEdge | Qt.Edge.RightEdge: Qt.CursorShape.SizeFDiagCursor,
        Qt.Edge.TopEdge | Qt.Edge.RightEdge: Qt.CursorShape.SizeBDiagCursor,
        Qt.Edge.BottomEdge | Qt.Edge.LeftEdge: Qt.CursorShape.SizeBDiagCursor,
    }

    def __init__(self, edges, parent):
        super().__init__(parent)
        self.edges = edges
        self.setCursor(self.CURSORS[edges])
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemResize(self.edges)


class Player(QMainWindow):
    BORDER = 6

    def __init__(self, port=PORT, settings_path=SETTINGS, diagnostics=None):
        super().__init__()
        for name in ('consola.ttf', 'consolab.ttf'):
            font_path = Path(os.environ.get('WINDIR', 'C:/Windows'))/'Fonts'/name
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))
        QFontDatabase.addApplicationFont(str(ROOT/'assets/RobotoMono-Regular.ttf'))
        self.settings_path = Path(settings_path)
        try:
            self.settings = json.loads(self.settings_path.read_text())
        except (OSError, ValueError):
            self.settings = {}
        if not isinstance(self.settings, dict):
            self.settings = {}
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.setWindowTitle('Eclipse Video')
        self.setWindowIcon(QIcon(str(ROOT/('assets/eclipse-app.ico' if WINDOWS else 'assets/eclipse-app.png'))))
        self.always_on_top = self.settings.get('alwaysOnTop') is True
        flags = Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint
        if self.always_on_top:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.resize(820, 503)
        self.setMinimumSize(340, self.BASE_HEIGHT)
        self.compact_level = 0
        self.owner = None
        self.owner_active = False
        self.last_message = 0.0
        self.seq = -1
        self.remote = None
        self.control = None
        self.control_seq = 0
        self.control_at = 0.0
        self.restore_volume = int(finite(self.settings.get('restoreVolume', self.settings.get('volume')), 50, 0, 100))
        self.deadline = None
        self.arm_request = None
        self.arm_until = 0
        self.frame_ms = self.frame_end_ms = 0.0
        self.frame_received = 0.0
        self.startup_ms = finite(self.settings.get('startupMs'), 40, 0, 150)
        self.displayed_ms = 0.0
        self.last_correction = 0.0
        self.last_target = 0.0
        self.last_drift = 0.0
        self.rate_trim = 0.0
        self.rate_samples = []
        self.rate_since = 0.0
        self.drift_since = None
        self.pending_seek = False
        self.latest = None
        self.present_queued = False
        self.media_path = None
        self.prepared = False
        self.media_error = ''
        self.diagnostics = Path(diagnostics) if diagnostics else None
        self.metrics = []
        self.scheduled_at = None
        self.played_at = None
        self.first_frame_at = None
        self.colors = palette(self.settings.get('theme', {}))
        self.audio = QAudioOutput(self)
        self.audio_ready = AudioReady(self.audio, self) if WINDOWS else None
        self.media = QMediaPlayer(self)
        self.media.setAudioOutput(self.audio)
        self.sink = QVideoSink(self)
        self.media.setVideoSink(self.sink)
        self.sink.videoFrameChanged.connect(self.frame)
        self.media.errorOccurred.connect(self.failed)
        self.media.durationChanged.connect(self.duration_changed)
        self.media.positionChanged.connect(self.position_changed)
        self.media.playbackStateChanged.connect(self.playback_changed)
        self.media.mediaStatusChanged.connect(self.media_status)
        self.installing = False
        self.checked_by_hand = False
        self.revealed = False
        self.leaving = False
        self.motion = {}
        self.updater = Updater(VERSION, UPDATES, self)
        self.updater.found.connect(self.update_found)
        self.updater.current.connect(self.update_current)
        self.updater.progress.connect(self.update_progress)
        self.updater.ready.connect(self.update_ready)
        self.updater.failed.connect(self.update_failed)
        self.build()
        self.edges = [Edge(edges, self) for edges in Edge.CURSORS]
        self.place_edges()
        self.apply_theme(self.colors)
        self.set_connected(False)
        self.audio.setVolume(self.volume.value()/100)
        self.audio.setMuted(self.mute.isChecked())
        self.bridge = Bridge(self, port, VERSION)
        self.bridge.received.connect(self.command)
        self.bridge.activated.connect(self.activate)
        self.timer = QTimer(self)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(8)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        QShortcut(QKeySequence('Space'), self, activated=self.toggle_play)
        QShortcut(QKeySequence('M'), self, activated=lambda: self.mute.toggle())
        QShortcut(QKeySequence('Left'), self, activated=lambda: self.step(-1))
        QShortcut(QKeySequence('Right'), self, activated=lambda: self.step(1))
        for keys, action in (('Ctrl+=', lambda: self.canvas.set_zoom(self.canvas.zoom*1.25)), ('Ctrl++', lambda: self.canvas.set_zoom(self.canvas.zoom*1.25)), ('Ctrl+-', lambda: self.canvas.set_zoom(self.canvas.zoom/1.25)), ('Ctrl+0', self.canvas.reset_zoom)):
            QShortcut(QKeySequence(keys), self, activated=action)
        last = self.settings.get('file')
        if last and Path(last).is_file():
            QTimer.singleShot(0, lambda: self.open_video(last))
        if self.auto_update.isChecked():
            QTimer.singleShot(2500, self.updater.check)

    def button(self, text, callback, parent=None, kind=None):
        b = QPushButton(text, parent)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setMinimumHeight(28)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.clicked.connect(callback)
        if kind:
            b.setObjectName(kind)
        return b

    @staticmethod
    def caption(text):
        label = QLabel(text)
        label.setObjectName('Caption')
        return label

    def build(self):
        root = QFrame()
        root.setObjectName('Root')
        root.setMinimumSize(320, 200)
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)
        title = Title()
        row = QHBoxLayout(title)
        self.title_row = row
        row.setContentsMargins(4, 0, 0, 0)
        row.setSpacing(6)
        self.dot = QLabel()
        self.dot.setObjectName('Dot')
        self.dot.setFixedSize(8, 8)
        self.dot.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.dot)
        self.status = QLabel('ECLIPSE VIDEO')
        self.status.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.status.setObjectName('Title')
        row.addWidget(self.status)
        self.state = QLabel('Not connected')
        self.state.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.state.setObjectName('Muted')
        row.addWidget(self.state)
        row.addStretch()
        self.filename = QLabel('')
        self.filename.setObjectName('Muted')
        self.filename.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        row.addWidget(self.filename)
        row.addSpacing(6)
        self.open_button = self.button('OPEN VIDEO', self.pick_file)
        row.addWidget(self.open_button)
        self.settings_button = self.button('SETTINGS', self.toggle_settings)
        self.settings_button.setCheckable(True)
        row.addWidget(self.settings_button)
        self.pin = self.button('PIN', lambda: None)
        self.pin.setCheckable(True)
        self.pin.setChecked(self.always_on_top)
        self.pin.setFixedWidth(46)
        self.pin.setToolTip('Keep Eclipse Video on top of other windows')
        self.pin.toggled.connect(self.set_pinned)
        row.addWidget(self.pin)
        row.addSpacing(6)
        for text, action, name in [('−', self.showMinimized, 'Window'), ('□', lambda: self.showNormal() if self.isMaximized() else self.showMaximized(), 'Window'), ('×', self.close, 'Close')]:
            b = self.button(text, action, kind=name)
            b.setFixedWidth(28)
            row.addWidget(b)
        layout.addWidget(title)
        self.banner = QFrame()
        self.banner.setObjectName('Banner')
        banner = QHBoxLayout(self.banner)
        banner.setContentsMargins(12, 6, 8, 6)
        banner.setSpacing(8)
        self.banner_text = QLabel('')
        banner.addWidget(self.banner_text)
        banner.addStretch()
        self.banner_action = self.button('UPDATE', self.update_action, kind='Primary')
        banner.addWidget(self.banner_action)
        banner.addWidget(self.button('LATER', lambda: self.slide(self.banner, False), kind='Ghost'))
        layout.addWidget(self.banner)
        self.banner.hide()
        self.options = QFrame()
        self.options.setObjectName('Panel')
        panel = QVBoxLayout(self.options)
        panel.setContentsMargins(12, 8, 12, 8)
        panel.setSpacing(6)
        options = QHBoxLayout()
        options.setSpacing(8)
        self.playback_caption = self.caption('PLAYBACK')
        options.addWidget(self.playback_caption)
        options.addSpacing(6)
        self.delay_label = QLabel('Delay (ms)')
        options.addWidget(self.delay_label)
        self.offset = QDoubleSpinBox()
        self.offset.setRange(-600000, 600000)
        self.offset.setDecimals(0)
        self.offset.setValue(finite(self.settings.get('delay'), 0, -600000, 600000))
        self.offset.valueChanged.connect(self.options_changed)
        self.offset.setToolTip('Positive delays the video. Negative advances it.')
        options.addWidget(self.spin_field(self.offset, 62, 'Delay'))
        options.addSpacing(10)
        self.speed_label = QLabel('Speed')
        options.addWidget(self.speed_label)
        self.speed = QDoubleSpinBox()
        self.speed.setRange(.25, 4)
        self.speed.setSingleStep(.05)
        self.speed.setSuffix('×')
        self.speed.setValue(finite(self.settings.get('speed'), 1, .25, 4))
        self.speed.valueChanged.connect(self.options_changed)
        options.addWidget(self.spin_field(self.speed, 52, 'Speed'))
        options.addStretch()
        self.reset_button = self.button('RESET', lambda: (self.offset.setValue(0), self.speed.setValue(1)), kind='Ghost')
        options.addWidget(self.reset_button)
        panel.addLayout(options)
        divider = QFrame()
        divider.setObjectName('Divider')
        divider.setFixedHeight(1)
        panel.addWidget(divider)
        updates = QHBoxLayout()
        updates.setSpacing(8)
        self.updates_caption = self.caption('UPDATES')
        updates.addWidget(self.updates_caption)
        updates.addSpacing(6)
        self.version_label = QLabel(f'Version {VERSION}')
        self.version_label.setObjectName('Muted')
        updates.addWidget(self.version_label)
        updates.addSpacing(10)
        self.auto_update = QCheckBox('Auto-update')
        self.auto_update.setChecked(self.settings.get('autoUpdate', True) is not False)
        self.auto_update.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.auto_update.setToolTip('Download new versions in the background and install them when you close the app')
        self.auto_update.toggled.connect(self.auto_update_changed)
        updates.addWidget(self.auto_update)
        updates.addStretch()
        self.update_status = QLabel('')
        self.update_status.setObjectName('Muted')
        updates.addWidget(self.update_status)
        self.update_button = self.button('CHECK FOR UPDATES', self.update_action, kind='Ghost')
        updates.addWidget(self.update_button)
        panel.addLayout(updates)
        layout.addWidget(self.options)
        self.options.hide()
        self.canvas = Canvas()
        self.canvas.open_file = self.open_video
        layout.addWidget(self.canvas, 1)
        self.seek = QSlider(Qt.Orientation.Horizontal)
        self.seek.setRange(0, 0)
        self.seek.setCursor(Qt.CursorShape.PointingHandCursor)
        self.seek.sliderPressed.connect(self.begin_seek)
        self.seek.sliderMoved.connect(self.update_timestamp)
        self.seek.valueChanged.connect(self.update_timestamp)
        self.seek.sliderReleased.connect(self.finish_seek)
        layout.addWidget(self.seek)
        controls = QHBoxLayout()
        self.controls_row = controls
        controls.setSpacing(6)
        self.previous = self.button('−1', lambda: self.step(-1), kind='Ghost')
        self.previous.setFixedWidth(38)
        self.previous.setToolTip('Previous frame  (Left)')
        controls.addWidget(self.previous)
        self.play = self.button('PLAY', self.toggle_play, kind='Primary')
        self.play.setFixedWidth(78)
        self.play.setToolTip('Play / pause  (Space)')
        controls.addWidget(self.play)
        self.next = self.button('+1', lambda: self.step(1), kind='Ghost')
        self.next.setFixedWidth(38)
        self.next.setToolTip('Next frame  (Right)')
        controls.addWidget(self.next)
        controls.addSpacing(6)
        self.timestamp = QLabel('00:00.000 / 00:00.000 · Frame 0')
        self.timestamp.setObjectName('Muted')
        controls.addWidget(self.timestamp)
        controls.addStretch()
        self.sync = QCheckBox('Sync to Eclipse')
        self.sync.setChecked(True)
        self.sync.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.sync.setToolTip('Follow the Eclipse timeline while the plugin is connected')
        self.sync.toggled.connect(self.sync_changed)
        self.mute = self.button('MUTE', lambda: None, kind='Ghost')
        self.mute.setCheckable(True)
        self.mute.setChecked(self.settings.get('muted', False))
        self.mute.setText('UNMUTE' if self.mute.isChecked() else 'MUTE')
        self.mute.setFixedWidth(68)
        self.mute.setToolTip('Mute  (M)')
        self.mute.toggled.connect(self.set_muted)
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(0 if self.mute.isChecked() else int(finite(self.settings.get('volume'), 50, 0, 100)))
        self.volume.setFixedWidth(90)
        self.volume.setCursor(Qt.CursorShape.PointingHandCursor)
        self.volume.valueChanged.connect(self.set_volume)
        self.volume.setToolTip('Volume')
        controls.addWidget(self.sync)
        controls.addSpacing(6)
        controls.addWidget(self.mute)
        controls.addWidget(self.volume)
        grip = QSizeGrip(self)
        grip.setFixedSize(12, 12)
        controls.addWidget(grip)
        layout.addLayout(controls)
        for label in (self.status, self.state, self.filename, self.timestamp, self.sync):
            label.setMinimumWidth(1)
        self.zoom_tip = 'Scroll to zoom, drag to pan, double-click to reset  (Ctrl+0)'
        self.canvas.setToolTip(self.zoom_tip)

    COMPACT_STEPS = 9

    def apply_compact(self, level):
        self.compact_level = level
        self.filename.setVisible(level < 1 and bool(self.filename.text()))
        self.volume.setVisible(level < 2)
        self.state.setVisible(level < 3)
        self.sync.setText('Sync' if level >= 5 else 'Sync to Eclipse')
        self.open_button.setText('OPEN' if level >= 6 else 'OPEN VIDEO')
        self.settings_button.setText('SET' if level >= 6 else 'SETTINGS')
        self.status.setVisible(level < 7)
        self.timestamp.setVisible(level < 8)
        self.version_label.setText(f'v{VERSION}' if level >= 3 else f'Version {VERSION}')
        self.update_status.setVisible(level < 3)
        self.delay_label.setText('Delay' if level >= 5 else 'Delay (ms)')
        self.playback_caption.setVisible(level < 6)
        self.speed_label.setVisible(level < 6)
        self.reset_button.setVisible(level < 6)
        self.updates_caption.setVisible(level < 6)
        if self.update_button.text() in ('CHECK FOR UPDATES', 'CHECK'):
            self.update_button.setText('CHECK' if level >= 4 else 'CHECK FOR UPDATES')
        self.previous.setVisible(level < 9)
        self.next.setVisible(level < 9)
        self.dot.setToolTip(self.state.text())
        self.update_timestamp(self.seek.value())
        self.title_row.invalidate()
        self.controls_row.invalidate()

    def fit_layout(self):
        if not hasattr(self, 'controls_row'):
            return
        room = self.centralWidget().width()-20
        for level in range(self.COMPACT_STEPS+1):
            self.apply_compact(level)
            if max(self.title_row.sizeHint().width(), self.controls_row.sizeHint().width()) <= room:
                break

    def spin_field(self, spin, width, name):
        field = QFrame()
        field.setObjectName('SpinField')
        row = QHBoxLayout(field)
        row.setContentsMargins(2, 2, 3, 2)
        row.setSpacing(1)
        spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        spin.setAlignment(Qt.AlignmentFlag.AlignRight)
        spin.setFixedWidth(width)
        row.addWidget(spin)
        for direction, arrow, callback in [('up', Qt.ArrowType.UpArrow, spin.stepUp), ('down', Qt.ArrowType.DownArrow, spin.stepDown)]:
            button = QToolButton()
            button.setObjectName(name + direction.title())
            button.setAccessibleName(f'{name} {direction}')
            button.setArrowType(arrow)
            button.setFixedSize(19, 24)
            button.setAutoRepeat(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(callback)
            row.addWidget(button)
        return field

    def check_icon(self, color):
        path = self.settings_path.parent/f'check-{QColor(color).name()[1:]}.png'
        if not path.is_file():
            image = QImage(26, 26, QImage.Format.Format_ARGB32)
            image.fill(Qt.GlobalColor.transparent)
            p = QPainter(image)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(QColor(color), 3.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            path_shape = QPainterPath()
            path_shape.moveTo(6, 13.5)
            path_shape.lineTo(11, 18.5)
            path_shape.lineTo(20.5, 7.5)
            p.drawPath(path_shape)
            p.end()
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                image.save(str(path))
            except OSError:
                return ''
        return path.as_posix()

    def apply_theme(self, raw):
        self.colors = palette(raw)
        c = {key: values[0] for key, values in self.colors.items()}
        bg = self.colors['Bg']
        text = QColor(c['Txt'])
        muted = text.darker(140).name()
        faint = text.darker(190).name()
        hover = QColor(c['TopBtn']).lighter(122).name()
        ghost = QColor(c['Pnl']).lighter(112).name()
        self.setStyleSheet(f'''
            QWidget {{ font-family: 'Roboto Mono'; font-size: 11px; color: {c['Txt']}; }}
            QFrame#Root {{ background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 {bg[0]},stop:1 {bg[-1]}); border: 1px solid {c['Strk']}; border-radius: 8px; }}
            QLabel#Title {{ font-size: 12px; font-weight: bold; letter-spacing: 1px; }}
            QLabel#Muted {{ color: {muted}; }}
            QLabel#Caption {{ color: {faint}; font-size: 10px; font-weight: bold; letter-spacing: 1px; }}
            QLabel#Dot {{ background: {faint}; border-radius: 4px; }}
            QLabel#Dot[connected="true"] {{ background: #5ad48a; }}
            QFrame#Panel {{ background: {c['Pnl']}; border: 1px solid {c['Strk']}; border-radius: 6px; }}
            QFrame#Banner {{ background: {c['TopBtn']}; border: 1px solid {c['Strk']}; border-left: 3px solid {QColor(c['MenuSel']).lighter(130).name()}; border-radius: 6px; }}
            QFrame#Banner QLabel {{ font-weight: bold; }}
            QFrame#Divider {{ background: {c['Div']}; border: none; }}
            QPushButton {{ background: {c['TopBtn']}; border: 1px solid transparent; border-radius: 5px; padding: 3px 10px; }}
            QPushButton:hover {{ border: 1px solid {c['Strk']}; background: {hover}; }}
            QPushButton:checked, QPushButton:pressed {{ background: {c['MenuSel']}; border-color: {c['Strk']}; }}
            QPushButton:disabled {{ color: {faint}; background: {c['Pnl']}; }}
            QPushButton#Primary {{ background: {c['MenuSel']}; font-weight: bold; }}
            QPushButton#Primary:hover {{ background: {QColor(c['MenuSel']).lighter(118).name()}; border-color: {QColor(c['MenuSel']).lighter(140).name()}; }}
            QPushButton#Primary:disabled {{ background: {c['Pnl']}; color: {faint}; }}
            QPushButton#Ghost {{ background: transparent; border: 1px solid {c['Strk']}; }}
            QPushButton#Ghost:hover {{ background: {ghost}; }}
            QPushButton#Ghost:checked {{ background: {c['MenuSel']}; }}
            QPushButton#Window, QPushButton#Close {{ background: transparent; border: none; color: {muted}; font-size: 13px; padding: 0; }}
            QPushButton#Window:hover {{ background: {ghost}; color: {c['Txt']}; }}
            QPushButton#Close:hover {{ background: #b8404a; color: white; }}
            QFrame#SpinField {{ background: {bg[-1]}; border: 1px solid {c['Strk']}; border-radius: 5px; }}
            QDoubleSpinBox {{ background: transparent; border: none; padding: 3px; }}
            QToolButton {{ background: {c['TopBtn']}; border: none; border-radius: 3px; padding: 0; }}
            QToolButton:hover {{ background: {hover}; }}
            QToolButton:pressed {{ background: {c['MenuSel']}; }}
            QSlider::groove:horizontal {{ height: 5px; background: {c['Div']}; border-radius: 2px; }}
            QSlider::sub-page:horizontal {{ background: {c['MenuSel']}; border-radius: 2px; }}
            QSlider::handle:horizontal {{ width: 12px; margin: -4px 0; background: {c['Txt']}; border-radius: 6px; }}
            QSlider::handle:horizontal:hover {{ background: white; }}
            QSlider::sub-page:horizontal:disabled {{ background: {c['Div']}; }}
            QSlider::handle:horizontal:disabled {{ background: {faint}; }}
            QCheckBox {{ spacing: 6px; }}
            QCheckBox::indicator {{ width: 13px; height: 13px; border: 1px solid {c['Strk']}; border-radius: 3px; background: {bg[-1]}; }}
            QCheckBox::indicator:hover {{ border-color: {QColor(c['Strk']).lighter(140).name()}; }}
            QCheckBox::indicator:checked {{ background: {c['MenuSel']}; border-color: {QColor(c['MenuSel']).lighter(140).name()}; image: url("{self.check_icon(c['Txt'])}"); }}
            QToolTip {{ background: {c['Pnl']}; color: {c['Txt']}; border: 1px solid {c['Strk']}; padding: 3px; }}
        ''')
        self.canvas.colors = self.colors
        self.canvas.update()

    def set_connected(self, connected):
        if self.dot.property('connected') == connected:
            return
        self.dot.setProperty('connected', connected)
        self.dot.style().unpolish(self.dot)
        self.dot.style().polish(self.dot)
        self.show_access_state()

    def show_access_state(self):
        self.state.setText('Connected' if self.dot.property('connected') else 'Not connected')
        self.dot.setToolTip(self.state.text())

    def show_filename(self):
        name = self.media_path.name if self.media_path else ''
        metrics = QFontMetrics(self.filename.font())
        budget = max(90, self.width()-620)
        self.filename.setMaximumWidth(budget)
        self.filename.setText(metrics.elidedText(name, Qt.TextElideMode.ElideMiddle, budget))
        self.filename.setToolTip(name)
        self.fit_layout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'filename'):
            self.show_filename()
        self.place_edges()

    def changeEvent(self, event):
        super().changeEvent(event)
        self.place_edges()

    def place_edges(self):
        if not hasattr(self, 'edges'):
            return
        w, h, b = self.width(), self.height(), self.BORDER
        c = b*2
        spots = {
            Qt.Edge.LeftEdge: (0, c, b, h-c*2),
            Qt.Edge.RightEdge: (w-b, c, b, h-c*2),
            Qt.Edge.TopEdge: (c, 0, w-c*2, b),
            Qt.Edge.BottomEdge: (c, h-b, w-c*2, b),
            Qt.Edge.TopEdge | Qt.Edge.LeftEdge: (0, 0, c, c),
            Qt.Edge.BottomEdge | Qt.Edge.RightEdge: (w-c, h-c, c, c),
            Qt.Edge.TopEdge | Qt.Edge.RightEdge: (w-c, 0, c, c),
            Qt.Edge.BottomEdge | Qt.Edge.LeftEdge: (0, h-c, c, c),
        }
        free = not (self.isMaximized() or self.isFullScreen())
        for edge in self.edges:
            edge.setGeometry(*spots[edge.edges])
            edge.setVisible(free)
            edge.raise_()

    def auto_update_changed(self, enabled):
        self.save()
        if enabled and not self.updater.installer:
            self.updater.check()

    def update_action(self):
        updater = self.updater
        if updater.installer:
            if updater.install(relaunch=True):
                self.installing = True
                self.close()
            return
        if updater.release:
            self.update_status.setText('Downloading…')
            self.banner_text.setText(f'Downloading Eclipse Video {updater.release["version"]}…')
            self.banner_action.setEnabled(False)
            updater.download()
            return
        self.update_status.setText('Checking…')
        self.update_button.setEnabled(False)
        self.checked_by_hand = True
        updater.check()

    def update_found(self, release):
        self.update_button.setEnabled(True)
        self.update_status.setText(f'{release["version"]} available')
        self.update_button.setText('DOWNLOAD UPDATE')
        if self.auto_update.isChecked():
            self.update_action()
            return
        self.banner_text.setText(f'Eclipse Video {release["version"]} is available')
        self.banner_action.setText('DOWNLOAD')
        self.banner_action.setEnabled(True)
        self.slide(self.banner, True)

    def update_current(self):
        self.update_button.setEnabled(True)
        self.update_status.setText(f'Up to date · checked {time.strftime("%H:%M")}')
        self.checked_by_hand = False

    def update_progress(self, percent):
        self.update_status.setText(f'Downloading {percent}%')

    def update_ready(self, path):
        version = self.updater.release['version']
        self.update_status.setText(f'{version} ready · installs on restart')
        self.update_button.setText('RESTART TO UPDATE')
        self.update_button.setEnabled(True)
        self.banner_text.setText(f'Eclipse Video {version} is ready')
        self.banner_action.setText('RESTART NOW')
        self.banner_action.setEnabled(True)
        self.slide(self.banner, True)

    def update_failed(self, message):
        self.update_button.setEnabled(True)
        self.banner_action.setEnabled(True)
        if self.updater.release:
            self.update_status.setText('Download failed · try again')
            self.update_button.setText('DOWNLOAD UPDATE')
        elif self.checked_by_hand:
            self.update_status.setText('Could not check · offline?')
        self.checked_by_hand = False

    def activate(self):
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def pick_file(self):
        path, _ = QFileDialog.getOpenFileName(self, 'Open video', str(self.media_path.parent if self.media_path else Path.home()/('Movies' if MAC else 'Videos')), 'Videos (*.mp4 *.mov *.mkv *.webm *.avi *.wmv *.m4v);;All files (*)')
        if path:
            self.open_video(path)

    def open_video(self, path):
        path = Path(path)
        if not path.is_file():
            return
        self.deadline = None
        self.media.pause()
        self.media_path = path
        self.prepared = False
        self.media_error = ''
        self.frame_ms = self.frame_end_ms = self.displayed_ms = self.last_target = self.last_drift = 0.0
        self.drift_since = None
        self.frame_received = 0.0
        self.pending_seek = False
        self.latest = None
        self.last_correction = time.perf_counter()
        self.played_at = self.first_frame_at = self.scheduled_at = None
        if self.arm_request:
            self.arm_request.finish({'error': 'video changed'})
            self.arm_request = None
        self.canvas.image = QImage()
        self.canvas.zoom = 1.0
        self.canvas.pan = QPointF(0, 0)
        self.canvas.setCursor(Qt.CursorShape.ArrowCursor)
        self.canvas.update()
        # A repeated source does not emit LoadedMedia again on every backend.
        self.media.setSource(QUrl())
        self.media.setSource(QUrl.fromLocalFile(str(path)))
        self.show_filename()
        self.filename.setToolTip(path.name)
        self.save()

    def failed(self, error, text):
        self.media_error = text or 'Cannot play this video'

    def media_status(self, status):
        ready = {QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia}
        if status in ready and not self.prepared:
            self.prepared = True
            self.media.pause()
            self.last_correction = time.perf_counter()
            target = target_ms(self.remote, self.last_correction, self.speed.value(), -self.offset.value()) if self.following() else 0
            self.media.setPosition(round(min(self.media.duration(), max(0, target))))
        if status == QMediaPlayer.MediaStatus.InvalidMedia:
            self.prepared = False

    def frame(self, frame):
        if not frame.isValid():
            return
        self.frame_ms = frame.startTime()/1000 if frame.startTime() >= 0 else self.media.position()
        self.frame_end_ms = frame.endTime()/1000
        self.frame_received = time.perf_counter()
        if self.played_at and not self.first_frame_at:
            self.first_frame_at = self.frame_received
            self.learn_startup((self.first_frame_at-self.played_at)*1000)
            self.metrics.append({'scheduled': self.scheduled_at, 'played': self.played_at, 'firstFrame': self.first_frame_at, 'frameMs': self.frame_ms})
        self.latest = (self.frame_ms, frame)
        if not self.present_queued:
            self.present_queued = True
            QTimer.singleShot(0, self.present_latest)

    def present_latest(self):
        self.present_queued = False
        if self.latest:
            latest, self.latest = self.latest, None
            self.present(*latest)

    def learn_startup(self, measured):
        # decoder wake-up time is stable per machine; keep a smoothed estimate to pre-roll the next start
        measured = finite(measured, self.startup_ms, 0, 150)
        self.startup_ms = round(self.startup_ms*.6 + measured*.4, 1)
        self.save()

    def frame_period(self):
        return 1000/float(self.media.metaData().value(QMediaMetaData.Key.VideoFrameRate) or 30)

    def present(self, position, frame):
        image = frame.toImage()
        if image.isNull():
            return
        self.displayed_ms = position
        self.canvas.image = image
        self.canvas.update()

    def duration_changed(self, duration):
        self.seek.setRange(0, duration)
        self.update_timestamp(self.seek.value())

    @staticmethod
    def clock_text(value):
        value = max(0, int(value))
        return f'{value//60000:02d}:{value//1000%60:02d}.{value%1000:03d}'

    def position_changed(self, value):
        if not self.seek.isSliderDown():
            self.seek.setValue(value)
            self.update_timestamp(value)

    def update_timestamp(self, value):
        if not hasattr(self, 'timestamp'):
            return
        fps = float(self.media.metaData().value(QMediaMetaData.Key.VideoFrameRate) or 30)
        frame = max(0, int(value*fps/1000 + .001))
        if getattr(self, 'compact_level', 0) >= 4:
            self.timestamp.setText(f'{self.clock_text(value)} · F{frame}')
        else:
            self.timestamp.setText(f'{self.clock_text(value)} / {self.clock_text(self.media.duration())} · Frame {frame}')

    def begin_seek(self):
        self.media.pause()

    def finish_seek(self):
        value = self.seek.value()
        if self.following():
            self.queue_control('seek', value)
        else:
            self.media.setPosition(value)

    def queue_control(self, action, position=None):
        if not self.following() or not self.remote.get('controllable', True):
            return
        self.control_seq += 1
        self.control_at = time.perf_counter()
        self.control = {'id': self.control_seq, 'action': action}
        if position is not None:
            self.control['position'] = max(0, (position+self.offset.value())/(1000*self.speed.value()))
        if action != 'play':
            self.deadline = None
            self.media.pause()
        self.refresh_play_label()

    def playback_changed(self, state):
        self.refresh_play_label()

    def wants_playback(self):
        if self.following():
            if self.control:
                return self.control['action'] == 'play'
            return bool(not self.seek.isSliderDown() and (self.remote.get('playing') or self.remote.get('preparing')))
        return self.media.isPlaying()

    def refresh_play_label(self):
        if hasattr(self, 'play'):
            text = 'PAUSE' if self.wants_playback() else 'PLAY'
            if self.play.text() != text:
                self.play.setText(text)

    def following(self):
        return bool(self.sync.isChecked() and self.owner and self.remote and time.perf_counter()-self.last_message < SESSION_TIMEOUT)

    def toggle_play(self):
        if not self.prepared:
            return
        if self.following():
            self.queue_control('pause' if self.wants_playback() else 'play')
            return
        if self.media.isPlaying():
            self.media.pause()
        else:
            self.media.setPlaybackRate(self.speed.value())
            self.media.play()

    def step(self, amount):
        fps = self.media.metaData().value(QMediaMetaData.Key.VideoFrameRate) or 30
        self.media.pause()
        value = max(0, min(self.media.duration(), round(self.seek.value()+amount*1000/float(fps))))
        self.seek.setValue(value)
        if self.following():
            self.queue_control('seek', value)
        else:
            self.media.setPosition(value)

    def set_muted(self, muted):
        if muted:
            self.restore_volume = self.volume.value()
        value = 0 if muted else self.restore_volume
        self.volume.blockSignals(True)
        self.volume.setValue(value)
        self.volume.blockSignals(False)
        self.audio.setVolume(value/100)
        self.audio.setMuted(muted)
        self.mute.setText('UNMUTE' if muted else 'MUTE')
        self.volume.setToolTip(f'Volume {value}%')
        self.save()

    def set_volume(self, value):
        if value > 0:
            self.restore_volume = value
            if self.mute.isChecked():
                self.mute.setChecked(False)
        self.audio.setVolume(value/100)
        self.volume.setToolTip(f'Volume {value}%')
        self.save()

    def options_changed(self):
        if hasattr(self, 'speed'):
            self.rate_samples.clear()
            self.rate_trim = 0.0
            self.media.setPlaybackRate(self.speed.value())
            if self.following():
                self.pending_seek = True
            self.last_correction = 0
            self.save()

    def sync_changed(self):
        if self.arm_request:
            self.arm_request.finish({'error': 'sync changed'})
            self.arm_request = None
        self.pending_seek = self.sync.isChecked()
        self.control = None
        self.deadline = None
        self.media.pause()
        self.reset_rate()
        self.save()

    def set_pinned(self, enabled):
        self.always_on_top = bool(enabled)
        visible, state, geometry = self.isVisible(), self.windowState(), self.geometry()
        without_activation = self.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self.always_on_top)
        self.setWindowState(state)
        if not state & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
            self.setGeometry(geometry)
        if visible:
            self.show()
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, without_activation)
        self.save()

    def toggle_settings(self):
        show = not self.options.isVisible() or self.motion.get(self.options) == 'closing'
        self.slide(self.options, show)
        self.settings_button.setChecked(show)

    BASE_HEIGHT = 220

    def make_room(self, opening=None, height=0):
        need = self.BASE_HEIGHT
        for panel in (self.banner, self.options):
            if panel is opening:
                need += height+8
            elif panel.isVisible() and self.motion.get(panel) != 'closing':
                need += panel.sizeHint().height()+8
        self.setMinimumHeight(need)
        if self.height() < need and not (self.isMaximized() or self.isFullScreen()):
            self.resize(self.width(), need)

    def slide(self, widget, show):
        if show and widget.isVisible() and self.motion.get(widget) != 'closing':
            return
        if not show and not widget.isVisible():
            return
        old = getattr(widget, 'motion', None)
        if old:
            old.stop()
        start = widget.height() if widget.isVisible() else 0
        if show:
            widget.setFixedHeight(max(0, start))
            widget.show()
            end = widget.sizeHint().height()
            self.make_room(widget, end)
        else:
            end = 0
        self.motion[widget] = 'opening' if show else 'closing'
        anim = QVariantAnimation(self)
        anim.setDuration(280 if show else 170)
        anim.setStartValue(float(start))
        anim.setEndValue(float(end))
        anim.setEasingCurve(QEasingCurve.Type.OutBack if show else QEasingCurve.Type.InCubic)
        anim.valueChanged.connect(lambda value: widget.setFixedHeight(int(value)))

        def settle():
            self.motion.pop(widget, None)
            widget.motion = None
            if show:
                widget.setMinimumHeight(0)
                widget.setMaximumHeight(16777215)
            else:
                widget.hide()
                widget.setMinimumHeight(0)
                widget.setMaximumHeight(16777215)
                self.make_room()

        anim.finished.connect(settle)
        widget.motion = anim
        anim.start()

    def showEvent(self, event):
        super().showEvent(event)
        if self.revealed:
            return
        self.revealed = True
        final = self.geometry()
        dx, dy = int(final.width()*.03), int(final.height()*.04)
        self.setWindowOpacity(0)
        self.setGeometry(final.adjusted(dx, dy, -dx, -dy))
        group = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self, b'windowOpacity', group)
        fade.setDuration(220)
        fade.setStartValue(0.0)
        fade.setEndValue(1.0)
        fade.setEasingCurve(QEasingCurve.Type.OutCubic)
        grow = QPropertyAnimation(self, b'geometry', group)
        grow.setDuration(300)
        grow.setStartValue(final.adjusted(dx, dy, -dx, -dy))
        grow.setEndValue(final)
        grow.setEasingCurve(QEasingCurve.Type.OutBack)
        group.addAnimation(fade)
        group.addAnimation(grow)
        group.start()
        self.intro = group

    def depart(self):
        final = self.geometry()
        dx, dy = int(final.width()*.03), int(final.height()*.04)
        group = QParallelAnimationGroup(self)
        fade = QPropertyAnimation(self, b'windowOpacity', group)
        fade.setDuration(170)
        fade.setStartValue(self.windowOpacity())
        fade.setEndValue(0.0)
        fade.setEasingCurve(QEasingCurve.Type.InCubic)
        group.addAnimation(fade)
        if not self.isMaximized():
            shrink = QPropertyAnimation(self, b'geometry', group)
            shrink.setDuration(170)
            shrink.setStartValue(final)
            shrink.setEndValue(final.adjusted(dx, dy, -dx, -dy))
            shrink.setEasingCurve(QEasingCurve.Type.InCubic)
            group.addAnimation(shrink)
        group.finished.connect(self.close)
        group.start()
        self.outro = group

    def save(self):
        if not hasattr(self, 'volume'):
            return
        data = {'alwaysOnTop': self.always_on_top, 'volume': self.volume.value(), 'restoreVolume': self.restore_volume, 'muted': self.mute.isChecked(), 'delay': self.offset.value(), 'speed': self.speed.value(), 'sync': self.sync.isChecked(), 'autoUpdate': self.auto_update.isChecked(), 'startupMs': self.startup_ms, 'theme': self.colors}
        if self.media_path:
            data['file'] = str(self.media_path)
        temporary = self.settings_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data, indent=2), encoding='utf-8')
        temporary.replace(self.settings_path)

    def snapshot(self):
        return {'alwaysOnTop': self.always_on_top, 'connected': bool(self.owner), 'ready': self.prepared, 'file': self.media_path.name if self.media_path else '', 'positionMs': self.media.position(), 'frameMs': self.frame_ms, 'displayedMs': self.displayed_ms, 'playing': self.media.isPlaying(), 'driftMs': round(self.last_drift, 2), 'scheduledAt': self.scheduled_at, 'playedAt': self.played_at, 'firstFrameAt': self.first_frame_at, 'sync': self.sync.isChecked(), 'delayMs': self.offset.value(), 'speed': self.speed.value(), 'volume': self.volume.value(), 'muted': self.mute.isChecked(), 'control': self.control}

    def command(self, request):
        if request.done.is_set():
            return
        try:
            self.handle(request)
        except Exception as error:
            request.finish({'error': f'player error: {error}'})

    def handle(self, request):
        data = request.data
        now = time.perf_counter()
        action = data.get('action')
        if action not in {'state', 'arm', 'start', 'stop', 'disconnect', 'status'}:
            return request.finish({'error': 'unknown command'})
        session = data.get('session')
        if not isinstance(session, str) or not 1 <= len(session) <= 100:
            return request.finish({'error': 'invalid session'})
        # a plugin whose editor is open takes over from one that is only idling in another Studio window
        active = action in {'state', 'arm', 'start', 'stop'} and bool(data.get('controllable', True))
        requesting_play = action in {'arm', 'start'} or (action == 'state' and bool(data.get('playing')))
        owner_playing = bool(self.remote and (self.remote.get('playing') or self.remote.get('preparing')))
        if self.owner and self.owner != session and now-self.last_message < SESSION_TIMEOUT and (self.owner_active or not active) and not (active and requesting_play and not owner_playing):
            return request.finish({'error': 'another Eclipse session is connected'})
        if self.owner != session:
            self.seq = -1
            self.remote = None
            self.control = None
            self.deadline = None
            if self.sync.isChecked():
                self.media.pause()
            if self.arm_request:
                self.arm_request.finish({'error': 'session changed'})
                self.arm_request = None
            self.pending_seek = False
        self.owner = session
        seq = int(finite(data.get('seq'), 0, 0, 2**53))
        # a sequence that jumps far backwards means the plugin restarted its counter
        if self.seq-10000 < seq <= self.seq:
            return request.finish(self.snapshot())
        self.seq = seq
        if action != 'status':
            self.owner_active = active
        self.last_message = now
        if self.control and finite(data.get('ack'), -1, -1, 2**53) >= self.control['id']:
            self.control = None
        if 'theme' in data:
            self.apply_theme(data['theme'])
        if self.arm_request and action in {'stop', 'disconnect'}:
            self.arm_request.finish({'error': 'superseded'})
            self.arm_request = None
        if action == 'disconnect':
            if self.sync.isChecked():
                self.media.pause()
            self.deadline = None
            self.remote = None
            self.owner = None
            self.control = None
            self.refresh_play_label()
            return request.finish(self.snapshot())
        if action in {'state', 'arm', 'start', 'stop'}:
            state = {'position': finite(data.get('position'), 0, 0, 86400), 'at': finite(data.get('at'), now, now-60, now+5),
                     'playing': bool(data.get('playing', False)), 'preparing': bool(data.get('preparing', False)), 'fps': finite(data.get('fps'), 60, 1, 1000),
                     'loop': bool(data.get('loop')), 'startTime': finite(data.get('startTime'), 0, 0, 86400), 'endTime': finite(data.get('endTime'), 0, 0, 86400),
                     'controllable': bool(data.get('controllable', True))}
            if action in {'arm', 'stop'}:
                state['playing'] = False
                state['preparing'] = action == 'arm'
            previous = self.remote
            if action == 'state' and previous and state['playing'] and previous.get('playing'):
                old = target_ms(previous, now, self.speed.value(), -self.offset.value())
                new = target_ms(state, now, self.speed.value(), -self.offset.value())
                delta = abs(new-old)
                cycle = (state['endTime']-state['startTime'])*1000*self.speed.value()
                if state['loop'] and cycle > 0:
                    delta = min(delta % cycle, cycle-delta % cycle)
                if delta > max(80, 2000/state['fps'])*self.speed.value():
                    self.pending_seek = True
            self.remote = state
            self.refresh_play_label()
            if action == 'state':
                if state['playing'] and state['at'] > now:
                    self.deadline = state['at']
                elif not state['playing'] or self.deadline is None or self.deadline <= now:
                    self.deadline = None
        if action == 'stop':
            self.deadline = None
            self.pending_seek = False
            if self.sync.isChecked():
                self.media.pause()
            if self.sync.isChecked() and self.prepared:
                target = min(self.media.duration(), max(0, target_ms(self.remote, now, self.speed.value(), -self.offset.value())))
                if abs(self.media.position()-target) > .5:
                    self.media.setPosition(round(target))
                self.last_target = target
                self.last_drift = 0.0
        if action == 'arm' and self.sync.isChecked() and self.prepared:
            self.deadline = None
            self.pending_seek = False
            self.media.pause()
            target = min(self.media.duration(), max(0, target_ms(self.remote, now, self.speed.value(), -self.offset.value())))
            if abs(self.media.position()-target) > .5:
                self.media.setPosition(round(target))
            if self.arm_request:
                self.arm_request.finish({'error': 'superseded'})
            self.arm_request = request
            self.arm_target = min(target, self.media.duration())
            self.arm_until = now+2
            self.finish_arm(now)
            return
        if action == 'start' and self.sync.isChecked() and self.prepared:
            self.pending_seek = False
            if self.arm_request:
                self.arm_request.finish({'error': 'superseded'})
                self.arm_request = None
            self.deadline = finite(data.get('deadline'), now, now-60, now+3)
            self.remote['at'] = self.deadline
            self.remote['playing'] = True
            self.remote['preparing'] = False
            self.media.pause()
            target = min(self.media.duration(), max(0, target_ms(self.remote, now, self.speed.value(), -self.offset.value())))
            if abs(self.media.position()-target) > .5:
                self.media.setPosition(round(target))
            self.last_target = target
            self.scheduled_at = self.deadline
            self.played_at = None
            self.first_frame_at = None
            self.timer.setInterval(1)
        self.refresh_play_label()
        request.finish(self.snapshot())

    def finish_arm(self, now):
        if not self.arm_request:
            return
        video_fps = float(self.media.metaData().value(QMediaMetaData.Key.VideoFrameRate) or 30)
        tolerance = max(1000/video_fps, 1000/(self.remote or {}).get('fps', 30))+2
        has_video = self.media.hasVideo()
        position = self.frame_ms if has_video else self.media.position()
        ready = abs(position-self.arm_target) <= tolerance
        if has_video and position <= self.arm_target < self.frame_end_ms:
            ready = True
        if ready or now >= self.arm_until:
            request, self.arm_request = self.arm_request, None
            result = self.snapshot()
            result['ready'] = ready
            request.finish(result)

    def tick(self):
        try:
            self.step_clock()
        except Exception as error:
            self.media_error = f'sync error: {error}'

    def reset_rate(self):
        self.rate_samples.clear()
        if self.rate_trim:
            self.rate_trim = 0.0
            self.media.setPlaybackRate(self.speed.value())

    def track_rate(self, now, speed):
        drift = self.last_drift / speed
        if now-self.last_correction < 1 or abs(drift) > 350:
            self.reset_rate()
            return
        if not self.rate_samples or now-self.rate_since > 1.5:
            self.rate_samples.clear()
            self.rate_since = now
        self.rate_samples.append(drift)
        if now-self.rate_since < 1:
            return
        average = sum(self.rate_samples) / len(self.rate_samples)
        enough = len(self.rate_samples) >= 12
        self.rate_samples.clear()
        if not enough:
            return
        trim = self.rate_trim
        if average < -40:
            trim = -.01
        elif average > 60:
            trim = .01
        elif (trim < 0 and average > -10) or (trim > 0 and average < 25):
            trim = 0.0
        if trim != self.rate_trim:
            self.rate_trim = trim
            self.media.setPlaybackRate(speed * (1 + trim))

    def step_clock(self):
        now = time.perf_counter()
        linked = self.following()
        interval = 1 if linked and self.deadline is not None else 8 if linked and self.remote.get('playing') else 16
        if self.timer.interval() != interval:
            self.timer.setInterval(interval)
        self.finish_arm(now)
        if self.owner and now-self.last_message >= SESSION_TIMEOUT:
            self.deadline = None
            self.remote = None
            self.owner = None
            self.control = None
            if self.sync.isChecked():
                self.media.pause()
            self.save()
        self.set_connected(bool(self.owner))
        self.filename.setToolTip(self.bridge.error or self.media_error or (str(self.media_path) if self.media_path else 'No video'))
        problem = self.bridge.error or self.media_error
        if self.canvas.error != problem:
            self.canvas.error = problem
            self.canvas.update()
        for control in [self.play, self.previous, self.next, self.seek]:
            control.setEnabled(self.prepared and (not linked or self.remote.get('controllable', True)))
        if self.control and now-self.control_at > 3:
            self.control = None
        self.refresh_play_label()
        if not linked or not self.prepared or self.arm_request or self.control or self.seek.isSliderDown():
            self.reset_rate()
            return
        if self.deadline is not None:
            self.reset_rate()
            pre_roll = 0 if self.media.hasAudio() else self.startup_ms/1000
            if not self.media.isPlaying() and now >= self.deadline-pre_roll:
                self.media.setPlaybackRate(self.speed.value())
                self.media.play()
                self.played_at = now
                self.last_correction = now
            if now < self.deadline:
                return
            self.deadline = None
            self.timer.setInterval(8)
            if not self.media.isPlaying():
                self.media.setPlaybackRate(self.speed.value())
                self.media.play()
                self.played_at = now
                self.last_correction = now
        state = self.remote
        target = target_ms(state, now, self.speed.value(), -self.offset.value())
        target = min(self.media.duration(), max(0, target))
        if not state['playing'] or target <= 0 or target >= self.media.duration():
            self.media.pause()
            self.reset_rate()
            if abs(self.media.position()-target) > .5:
                self.media.setPosition(round(target))
            self.last_target = target
            self.pending_seek = False
            self.drift_since = None
            return
        period = (state['endTime'] - state.get('startTime', 0)) * 1000 * self.speed.value()
        wrapped = state['loop'] and period > 0 and self.last_target-target > min(200, period/2)
        if self.pending_seek or wrapped:
            self.media.setPosition(round(target))
            self.last_correction = now
            self.pending_seek = False
            self.drift_since = None
        if not self.media.isPlaying():
            if abs(self.media.position()-target) > 200:
                self.media.setPosition(round(target))
            self.media.setPlaybackRate(self.speed.value())
            self.media.play()
            self.last_correction = now
        self.last_drift = target-self.media.position()
        recover, self.drift_since = recovery_due(self.last_drift, now, self.last_correction, self.drift_since)
        if recover:
            self.media.setPosition(round(target))
            self.last_correction = now
            self.drift_since = None
        self.track_rate(now, self.speed.value())
        self.last_target = target

    def closeEvent(self, event):
        if not self.leaving:
            self.leaving = True
            event.ignore()
            self.depart()
            return
        self.timer.stop()
        self.media.stop()
        if self.audio_ready:
            self.audio_ready.close()
        if self.arm_request:
            self.arm_request.finish({'error': 'player closed'})
        self.save()
        self.bridge.close()
        if self.diagnostics:
            self.diagnostics.write_text(json.dumps(self.metrics, indent=2))
        if not self.installing and self.auto_update.isChecked():
            self.updater.install(relaunch=False)
        event.accept()


def main():
    if WINDOWS:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID('riftkuro.EclipseVideo')
    args = argparse.ArgumentParser()
    args.add_argument('--port', type=int, default=PORT)
    args.add_argument('--settings', type=Path, default=SETTINGS)
    args.add_argument('--video', type=Path)
    args.add_argument('--diagnostics', type=Path)
    options = args.parse_args()
    options.settings.parent.mkdir(parents=True, exist_ok=True)
    lock_path = options.settings.parent/f'.player-{options.port}.lock'
    if lock_path.exists() and activate_existing(options.port):
        return 0
    app = QApplication(sys.argv)
    app.setApplicationName('Eclipse Video')
    lock = QLockFile(str(lock_path))
    if not lock.tryLock(0):
        if not activate_existing(options.port):
            from PySide6.QtWidgets import QMessageBox
            QMessageBox.information(None, 'Eclipse Video already running',
                f'Close the existing copy of Eclipse Video, then open version {VERSION} again. '
                'The running copy could not be brought to the front.')
        return 0
    window = Player(options.port, options.settings, options.diagnostics)
    if options.video:
        window.open_video(options.video)
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
    window.show()
    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
