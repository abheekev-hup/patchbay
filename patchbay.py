"""
Patchbay - send each Windows app to its own audio output.

  YouTube Music  ->  Speakers
  CapCut         ->  Headphones

Works on Windows 10 (1803+) and Windows 11.   pip install -r requirements.txt
Run:  python patchbay.py
"""
import ctypes
import json
import os
import sys
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path

import numpy as np
import psutil
from comtypes import CLSCTX_ALL, CoInitialize, CoUninitialize, GUID
from pycaw.pycaw import (AudioUtilities, IAudioMeterInformation,
                         IAudioSessionControl2, IAudioSessionManager2)
from PySide6 import QtCore, QtGui, QtWidgets

from enhancer import (BANDS, DEFAULT, PRESETS, Core, build_sos, find_index, is_cable_in,
                      is_cable_out, list_devices, response_db)

CONFIG = Path(os.getenv("APPDATA", Path.home())) / "Patchbay" / "routes.json"
NICE = {"msedge": "Microsoft Edge", "chrome": "Google Chrome", "firefox": "Firefox",
        "capcut": "CapCut", "spotify": "Spotify", "vlc": "VLC", "brave": "Brave"}


# ----------------------------------------------------------------- routing --
class Router:
    """Per-app endpoint routing through the Windows AudioPolicyConfig factory
    (the same mechanism Settings > Sound > Volume mixer uses)."""
    # Windows 11 / 10 21H2+ use the first IID, older Windows 10 builds the second.
    # Both expose the same method layout, so we try them in order.
    _IIDS = ("{2a59116d-6c4f-45e0-a74f-707e3fef9258}",
             "{ab3d4648-e242-459f-b02f-541c70306324}")
    _PRE, _POST = r"\\?\SWD#MMDEVAPI#", "#{e6327cad-dcec-4949-ae8a-991e976a79d2}"
    _SET = 25  # vtable slot of SetPersistedDefaultAudioEndpoint

    def __init__(self):
        if sys.getwindowsversion().build < 17134:
            raise RuntimeError("Per-app routing needs Windows 10 version 1803 or newer.")
        cb = ctypes.windll.combase
        cb.WindowsCreateString.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                           ctypes.POINTER(ctypes.c_void_p)]
        cb.WindowsDeleteString.argtypes = [ctypes.c_void_p]
        cb.RoGetActivationFactory.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID),
                                              ctypes.POINTER(ctypes.c_void_p)]
        self._cb = cb
        cls = "Windows.Media.Internal.AudioPolicyConfig"
        hs, obj, hr = ctypes.c_void_p(), ctypes.c_void_p(), -1
        cb.WindowsCreateString(cls, len(cls), ctypes.byref(hs))
        for iid in self._IIDS:
            obj = ctypes.c_void_p()
            hr = cb.RoGetActivationFactory(hs, ctypes.byref(GUID(iid)), ctypes.byref(obj))
            if hr == 0 and obj.value:
                break
        cb.WindowsDeleteString(hs)
        if hr != 0 or not obj.value:
            raise RuntimeError(f"Audio policy service unavailable (0x{hr & 0xFFFFFFFF:08X}).")
        vtbl = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0],
                           ctypes.POINTER(ctypes.c_void_p))
        proto = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, wintypes.UINT,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
        self._obj, self._fn = obj, proto(vtbl[self._SET])

    def route(self, pid, endpoint_id):
        """endpoint_id=None clears the override (back to system default)."""
        hs = ctypes.c_void_p()
        if endpoint_id:
            s = self._PRE + endpoint_id + self._POST
            self._cb.WindowsCreateString(s, len(s), ctypes.byref(hs))
        try:
            for role in (0, 1):  # console, multimedia
                self._fn(self._obj, pid, 0, role, hs)
        finally:
            if hs.value:
                self._cb.WindowsDeleteString(hs)


# ------------------------------------------------------------------ engine --
class Engine(QtCore.QThread):
    """Polls devices + audio sessions, meters them, and enforces saved rules."""
    snapshot = QtCore.Signal(object, object)
    status = QtCore.Signal(str, bool)  # message, is_error

    def __init__(self, rules):
        super().__init__()
        self.rules, self._stop, self._clear = rules, False, deque()
        self._last = {}

    def stop(self):
        self._stop = True
        self.wait(2000)

    def clear(self, exe):
        self._clear.append(exe)

    def run(self):
        CoInitialize()
        router, err = None, None
        try:
            router = Router()
        except Exception as e:  # keep the UI alive, show why routing is off
            err = str(e)
        self.enum = AudioUtilities.GetDeviceEnumerator()
        tick, devices, fails = 0, [], 0
        while not self._stop:
            try:
                if tick % 8 == 0:
                    devices = self._devices()
                apps = self._scan(devices)
                if router:
                    self._apply(router, apps, {d["id"] for d in devices})
                self.snapshot.emit(devices, apps)
                self.status.emit(err or "Routing active", bool(err))
                fails = 0
            except Exception as e:
                fails += 1
                self.status.emit(f"Retrying… ({e})", True)
                time.sleep(min(5, fails))  # back off instead of hammering COM
                tick = -1  # force a device refresh next pass
            tick += 1
            self.msleep(250)
        CoUninitialize()

    def _devices(self):
        names = {}
        for d in AudioUtilities.GetAllDevices():
            names[d.id] = d.FriendlyName
        default = self.enum.GetDefaultAudioEndpoint(0, 1).GetId()
        coll = self.enum.EnumAudioEndpoints(0, 1)  # render, active only
        out = []
        for i in range(coll.GetCount()):
            did = coll.Item(i).GetId()
            name = names.get(did, did)
            if "cable input" in name.lower():
                name += "  ·  Enhancer"
            out.append({"id": did, "name": name, "default": did == default})
        return sorted(out, key=lambda d: (not d["default"], d["name"].lower()))

    def _scan(self, devices):
        apps = {}
        for dev in devices:
            mgr = self.enum.GetDevice(dev["id"]).Activate(
                IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
            en = mgr.GetSessionEnumerator()
            for i in range(en.GetCount()):
                ctl = en.GetSession(i)
                pid = ctl.QueryInterface(IAudioSessionControl2).GetProcessId()
                if not pid or pid == os.getpid():  # never list ourselves: the enhancer's
                    continue                      # output would loop back through the cable
                try:
                    exe = psutil.Process(pid).name().lower()
                except psutil.Error:
                    continue
                peak = ctl.QueryInterface(IAudioMeterInformation).GetPeakValue()
                a = apps.setdefault(exe, {"pids": {}, "peak": 0.0, "active": False})
                a["pids"].setdefault(pid, set()).add(dev["id"])
                a["peak"] = max(a["peak"], peak)
                a["active"] |= ctl.GetState() == 1
        return apps

    def _apply(self, router, apps, valid):
        while self._clear:
            exe = self._clear.popleft()
            for pid in apps.get(exe, {}).get("pids", {}):
                router.route(pid, None)
        now = time.time()
        for exe, rule in dict(self.rules).items():
            target = rule["id"]
            if exe not in apps or target not in valid:
                continue  # app closed or device unplugged: rule is kept for later
            for pid, on in apps[exe]["pids"].items():
                if target in on or now - self._last.get(pid, 0) < 4:
                    continue
                router.route(pid, target)
                self._last[pid] = now


# --------------------------------------------------------------------- GUI --
# tokens: a dark broadcast console, one amber accent (the VU lamp)
CONSOLE, RACK, STRIP = "#171614", "#1F1D1A", "#282521"
HAIRLINE, INK, TAPE = "#35312B", "#EDE7DB", "#8E877A"
VU, VU_HOT, FAULT = "#F2A93B", "#E8643B", "#E8643B"

QSS = f"""
* {{ font-family: 'Segoe UI Variable Text','Segoe UI'; color: {INK}; font-size: 13px; }}
QWidget#root {{ background: {CONSOLE}; }}
QLabel#brand {{ font-family: 'Bahnschrift'; font-size: 15px; letter-spacing: 3px; font-weight: 600; }}
QLabel#tagline, QLabel#sub {{ color: {TAPE}; }}
QLabel#sub {{ font-size: 12px; }}
QLabel#section {{ font-family: 'Bahnschrift'; color: {TAPE}; font-size: 11px; letter-spacing: 2px; }}
QFrame#row {{ background: {RACK}; border: 1px solid {HAIRLINE}; border-radius: 8px; }}
QFrame#row[live="true"] {{ background: {STRIP}; }}
QFrame#out {{ background: {RACK}; border: 1px solid {HAIRLINE}; border-radius: 8px; }}
QLabel#tile {{ background: {STRIP}; border-radius: 6px; font-family: 'Bahnschrift'; font-size: 15px; font-weight: 600; }}
QLabel#appname {{ font-size: 14px; font-weight: 600; }}
QLabel#devname {{ font-weight: 600; }}
QLabel#tag {{ color: {VU}; font-family: 'Bahnschrift'; font-size: 10px; letter-spacing: 1.5px; }}
QPushButton#pick {{ background: {CONSOLE}; border: 1px solid {HAIRLINE}; border-radius: 6px;
                    padding: 7px 12px; text-align: left; min-width: 210px; }}
QPushButton#pick:hover {{ border-color: {TAPE}; }}
QPushButton#pick:focus {{ border-color: {VU}; }}
QPushButton#pick[routed="true"] {{ border-color: {VU}; }}
QPushButton#pick[lost="true"] {{ border-color: {FAULT}; color: {FAULT}; }}
QPushButton::menu-indicator {{ image: none; width: 0; }}
QPushButton#ghost {{ background: transparent; border: 1px solid {HAIRLINE}; border-radius: 6px; padding: 6px 12px; }}
QPushButton#ghost:hover {{ border-color: {TAPE}; }}
QMenu {{ background: {RACK}; border: 1px solid {HAIRLINE}; padding: 4px; }}
QMenu::item {{ padding: 7px 28px 7px 12px; border-radius: 4px; }}
QMenu::item:selected {{ background: {STRIP}; }}
QPushButton#tab {{ background: transparent; border: 0; border-bottom: 2px solid transparent;
                   padding: 6px 4px; margin-right: 14px; font-family: 'Bahnschrift'; letter-spacing: 1.5px; color: {TAPE}; }}
QPushButton#tab:checked {{ color: {INK}; border-bottom-color: {VU}; }}
QPushButton#power {{ background: {CONSOLE}; border: 1px solid {HAIRLINE}; border-radius: 6px; padding: 7px 16px;
                    font-family: 'Bahnschrift'; letter-spacing: 1.5px; }}
QPushButton#power:checked {{ background: {VU}; border-color: {VU}; color: {CONSOLE}; font-weight: 700; }}
QPushButton#chip {{ background: transparent; border: 1px solid {HAIRLINE}; border-radius: 12px; padding: 5px 13px; }}
QPushButton#chip:hover {{ border-color: {TAPE}; }}
QPushButton#chip:checked {{ border-color: {VU}; }}
QLabel#banner {{ background: {RACK}; border: 1px solid {HAIRLINE}; border-radius: 8px; padding: 10px 14px; color: {TAPE}; }}
QSlider::groove:vertical {{ background: {HAIRLINE}; width: 3px; border-radius: 1px; }}
QSlider::groove:horizontal {{ background: {HAIRLINE}; height: 3px; border-radius: 1px; }}
QSlider::handle:vertical {{ background: {INK}; height: 14px; margin: 0 -6px; border-radius: 3px; }}
QSlider::handle:horizontal {{ background: {INK}; width: 14px; margin: -6px 0; border-radius: 3px; }}
QSlider::handle:hover {{ background: {VU}; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ border: 0; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; }}
QScrollBar::handle:vertical {{ background: {HAIRLINE}; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
"""


class Meter(QtWidgets.QWidget):
    N, W, GAP = 16, 3, 2

    def __init__(self):
        super().__init__()
        self.setFixedSize(self.N * self.W + (self.N - 1) * self.GAP, 12)
        self.level = self.target = 0.0
        self.live = False
        t = QtCore.QTimer(self)
        t.timeout.connect(self._tick)
        t.start(33)

    def set_peak(self, peak, live):
        self.target, self.live = min(1.0, peak ** 0.5), live

    def _tick(self):
        new = max(self.target, self.level * 0.86)
        self.target *= 0.9
        if abs(new - self.level) > 0.004:
            self.level = new
            self.update()

    def paintEvent(self, _):
        p = QtGui.QPainter(self)
        lit = round(self.level * self.N) if self.live else 0
        for i in range(self.N):
            on = i < lit
            col = QtGui.QColor(VU_HOT if i >= self.N - 2 else VU) if on else QtGui.QColor(HAIRLINE)
            p.fillRect(i * (self.W + self.GAP), 0, self.W, 12, col)


class AppRow(QtWidgets.QFrame):
    def __init__(self, exe, on_pick):
        super().__init__()
        self.exe, self._on_pick, self._sig = exe, on_pick, None
        self.setObjectName("row")
        base = exe.removesuffix(".exe")
        self.display = NICE.get(base, base[:1].upper() + base[1:])
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(14)
        tile = QtWidgets.QLabel(self.display[:1].upper())
        tile.setObjectName("tile")
        tile.setFixedSize(38, 38)
        tile.setAlignment(QtCore.Qt.AlignCenter)
        text = QtWidgets.QVBoxLayout()
        text.setSpacing(2)
        self.name = QtWidgets.QLabel(self.display)
        self.name.setObjectName("appname")
        self.sub = QtWidgets.QLabel()
        self.sub.setObjectName("sub")
        text.addWidget(self.name)
        text.addWidget(self.sub)
        self.meter = Meter()
        self.btn = QtWidgets.QPushButton()
        self.btn.setObjectName("pick")
        self.btn.setCursor(QtCore.Qt.PointingHandCursor)
        self.menu = QtWidgets.QMenu(self)
        self.btn.setMenu(self.menu)
        lay.addWidget(tile)
        lay.addLayout(text, 1)
        lay.addWidget(self.meter)
        lay.addWidget(self.btn)

    def refresh(self, info, rule, devices):
        names = {d["id"]: d["name"] for d in devices}
        sig = (tuple((d["id"], d["name"]) for d in devices), rule["id"] if rule else None)
        if sig != self._sig:  # rebuild the menu only when something changed
            self._sig = sig
            self.menu.clear()
            self.menu.addAction("System default").triggered.connect(lambda: self._on_pick(self.exe, None))
            self.menu.addSeparator()
            for d in devices:
                a = self.menu.addAction(("✓  " if rule and rule["id"] == d["id"] else "     ") + d["name"])
                a.triggered.connect(lambda _=False, d=d: self._on_pick(self.exe, d))
        lost = bool(rule) and rule["id"] not in names
        label = "System default" if not rule else rule["name"] + ("  (unplugged)" if lost else "")
        self.btn.setText(self.btn.fontMetrics().elidedText(label + "   ▾", QtCore.Qt.ElideRight, 190))
        for k, v in (("routed", bool(rule) and not lost), ("lost", lost)):
            self.btn.setProperty(k, v)
        live = bool(info and info["active"])
        if info is None:
            self.sub.setText("Not running · route is remembered")
        else:
            where = [names[i] for ids in info["pids"].values() for i in ids if i in names]
            self.sub.setText(("Playing on " if live else "Idle · last on ") + (where[0] if where else "—"))
        self.meter.set_peak(info["peak"] if info else 0, live)
        self.setProperty("live", live)
        for w in (self, self.btn):
            w.style().unpolish(w)
            w.style().polish(w)


class OutputCard(QtWidgets.QFrame):
    def __init__(self):
        super().__init__()
        self.setObjectName("out")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(3)
        top = QtWidgets.QHBoxLayout()
        self.name = QtWidgets.QLabel()
        self.name.setObjectName("devname")
        self.tag = QtWidgets.QLabel("DEFAULT")
        self.tag.setObjectName("tag")
        top.addWidget(self.name, 1)
        top.addWidget(self.tag)
        self.apps = QtWidgets.QLabel()
        self.apps.setObjectName("sub")
        self.apps.setWordWrap(True)
        lay.addLayout(top)
        lay.addWidget(self.apps)

    def refresh(self, dev, routed, note=None):
        self.name.setText(self.name.fontMetrics().elidedText(dev["name"], QtCore.Qt.ElideRight, 150))
        self.tag.setVisible(dev["default"])
        line = ", ".join(routed) if routed else "Nothing routed here"
        self.apps.setText(f"{note}\n{line}" if note else line)


class Pick(QtWidgets.QPushButton):
    """Button + popup menu; used wherever a value is chosen from a list."""
    chosen = QtCore.Signal(object)

    def __init__(self):
        super().__init__()
        self.setObjectName("pick")
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.menu = QtWidgets.QMenu(self)
        self.setMenu(self.menu)

    def set_items(self, items, current):
        self.menu.clear()
        text = "—"
        for label, val in items:
            if val == current:
                text = label
            a = self.menu.addAction(("✓  " if val == current else "     ") + label)
            a.triggered.connect(lambda _=False, v=val: self.chosen.emit(v))
        self.setText(self.fontMetrics().elidedText(text + "   ▾", QtCore.Qt.ElideRight, 250))


class Curve(QtWidgets.QWidget):
    """Live frequency-response plot of whatever the enhancer is doing."""
    DB = 15

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(180)
        self.freqs = np.geomspace(20, 20000, 160)
        self.db = np.zeros_like(self.freqs)

    def set_sos(self, sos, fs):
        self.db = response_db(sos, fs, self.freqs)
        self.update()

    def _x(self, f, w):
        return (np.log10(f) - np.log10(20)) / 3 * w

    def paintEvent(self, _):
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.Antialiasing)
        w, h = self.width() - 1, self.height() - 18
        y = lambda d: h / 2 - d / self.DB * (h / 2 - 4)
        p.setFont(QtGui.QFont("Bahnschrift", 8))
        for d in (-12, -6, 0, 6, 12):
            p.setPen(QtGui.QPen(QtGui.QColor(TAPE if d == 0 else HAIRLINE), 1))
            p.drawLine(0, int(y(d)), w, int(y(d)))
        for f, lab in ((100, "100"), (1000, "1k"), (10000, "10k")):
            x = int(self._x(f, w))
            p.setPen(QtGui.QColor(HAIRLINE))
            p.drawLine(x, 0, x, h)
            p.setPen(QtGui.QColor(TAPE))
            p.drawText(x + 4, h + 13, lab + " Hz" if f == 1000 else lab)
        path = QtGui.QPainterPath()
        for i, (f, d) in enumerate(zip(self.freqs, np.clip(self.db, -self.DB, self.DB))):
            pt = QtCore.QPointF(self._x(f, w), y(d))
            path.moveTo(pt) if i == 0 else path.lineTo(pt)
        p.setPen(QtGui.QPen(QtGui.QColor(VU), 2.2, QtCore.Qt.SolidLine, QtCore.Qt.RoundCap, QtCore.Qt.RoundJoin))
        p.drawPath(path)


class EnhancerPage(QtWidgets.QWidget):
    """Apps -> 'CABLE Input' (Routing tab) -> this -> your real output device."""
    ENH = CONFIG.with_name("enhancer.json")

    def __init__(self):
        super().__init__()
        self.core = Core()
        self.cfg = self._load()
        self.preset_btns, self.bands, self.tone = {}, [], {}
        self._wait, self._retry_at = False, 0.0

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(8)
        self.power = QtWidgets.QPushButton("ENHANCER OFF")
        self.power.setObjectName("power")
        self.power.setCheckable(True)
        self.power.setCursor(QtCore.Qt.PointingHandCursor)
        self.power.clicked.connect(self.toggle_power)
        self.byp = QtWidgets.QPushButton("Bypass")
        self.byp.setObjectName("ghost")
        self.byp.setCheckable(True)
        self.byp.setToolTip("Hear the original sound to compare")
        self.byp.clicked.connect(self.changed)
        top.addWidget(self.power)
        top.addWidget(self.byp)
        top.addSpacing(16)
        for name in PRESETS:
            b = QtWidgets.QPushButton(name)
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setCursor(QtCore.Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, n=name: self.apply_preset(n))
            self.preset_btns[name] = b
            top.addWidget(b)
        top.addStretch()
        self.meter = Meter()
        top.addWidget(self.meter)
        root.addLayout(top)

        self.banner = QtWidgets.QLabel()
        self.banner.setObjectName("banner")
        self.banner.setWordWrap(True)
        self.banner.setOpenExternalLinks(True)
        root.addWidget(self.banner)

        main = QtWidgets.QHBoxLayout()
        main.setSpacing(28)
        root.addLayout(main, 1)

        left = QtWidgets.QVBoxLayout()
        left.setSpacing(10)
        left.addWidget(self._label("RESPONSE"))
        self.curve = Curve()
        left.addWidget(self.curve, 1)
        row = QtWidgets.QHBoxLayout()
        for f in BANDS:
            col = QtWidgets.QVBoxLayout()
            col.setSpacing(4)
            val = QtWidgets.QLabel("0")
            val.setObjectName("sub")
            val.setAlignment(QtCore.Qt.AlignCenter)
            s = QtWidgets.QSlider(QtCore.Qt.Vertical)
            s.setRange(-24, 24)  # half-dB steps
            s.setFixedHeight(110)
            s.setCursor(QtCore.Qt.PointingHandCursor)
            s.valueChanged.connect(self.changed)
            s.sliderPressed.connect(self._manual)
            lab = QtWidgets.QLabel(f"{f // 1000}k" if f >= 1000 else str(f))
            lab.setObjectName("sub")
            lab.setAlignment(QtCore.Qt.AlignCenter)
            col.addWidget(val)
            col.addWidget(s, 1, QtCore.Qt.AlignHCenter)
            col.addWidget(lab)
            row.addLayout(col)
            self.bands.append((s, val))
        left.addLayout(row)
        main.addLayout(left, 3)

        right = QtWidgets.QVBoxLayout()
        right.setSpacing(8)
        right.addWidget(self._label("SOURCE"))
        self.src = Pick()
        self.src.chosen.connect(lambda v: self._pick("source", v))
        right.addWidget(self.src)
        right.addWidget(self._label("OUTPUT"))
        self.dst = Pick()
        self.dst.chosen.connect(lambda v: self._pick("output", v))
        right.addWidget(self.dst)
        refresh = QtWidgets.QPushButton("Rescan devices")
        refresh.setObjectName("ghost")
        refresh.clicked.connect(self.rescan)
        right.addWidget(refresh)
        right.addSpacing(10)
        right.addWidget(self._label("TONE"))
        for key, name in (("clarity", "Clarity"), ("bass", "Bass"),
                          ("surround", "Surround"), ("boost", "Loudness")):
            line = QtWidgets.QHBoxLayout()
            n = QtWidgets.QLabel(name)
            n.setFixedWidth(70)
            s = QtWidgets.QSlider(QtCore.Qt.Horizontal)
            s.setRange(0, 100)
            s.setCursor(QtCore.Qt.PointingHandCursor)
            v = QtWidgets.QLabel("0%")
            v.setObjectName("sub")
            v.setFixedWidth(38)
            v.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
            s.valueChanged.connect(self.changed)
            s.sliderPressed.connect(self._manual)
            line.addWidget(n)
            line.addWidget(s, 1)
            line.addWidget(v)
            right.addLayout(line)
            self.tone[key] = (s, v)
        right.addStretch()
        self.status = QtWidgets.QLabel()
        self.status.setObjectName("sub")
        self.status.setWordWrap(True)
        right.addWidget(self.status)
        main.addLayout(right, 1)

        self._loading = True
        self.rescan()
        self._set_ui(self.cfg.get("params", DEFAULT))
        self.byp.setChecked(self.cfg.get("bypass", False))
        self._loading = False
        self.changed()

        QtCore.QTimer(self, interval=33, timeout=lambda: self.meter.set_peak(
            self.core.peak, self.core.running)).start()
        QtCore.QTimer(self, interval=1000, timeout=self.watchdog).start()
        if self.cfg.get("power"):
            self.power.setChecked(True)
            self.toggle_power()

    @staticmethod
    def _label(t):
        l = QtWidgets.QLabel(t)
        l.setObjectName("section")
        return l

    # ---- persistence
    def _load(self):
        try:
            return json.loads(self.ENH.read_text("utf-8"))
        except Exception:
            return {}

    def _save(self):
        try:
            self.ENH.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.ENH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.cfg, indent=2), "utf-8")
            tmp.replace(self.ENH)
        except OSError:
            pass

    # ---- parameters
    def _params(self):
        p = {"eq": [s.value() / 2 for s, _ in self.bands]}
        p.update({k: s.value() for k, (s, _) in self.tone.items()})
        return p

    def _set_ui(self, p):
        for (s, _), g in zip(self.bands, p["eq"]):
            s.setValue(round(g * 2))
        for k, (s, _) in self.tone.items():
            s.setValue(p[k])

    def _manual(self):
        for b in self.preset_btns.values():
            b.setChecked(False)

    def apply_preset(self, name):
        self._loading = True
        self._set_ui(PRESETS[name])
        self._loading = False
        for n, b in self.preset_btns.items():
            b.setChecked(n == name)
        self.cfg["preset"] = name
        self.changed()

    def changed(self, *_):
        for (s, v) in self.bands:
            v.setText(f"{s.value() / 2:+.1f}".replace("+0.0", "0").replace("-0.0", "0"))
        for k, (s, v) in self.tone.items():
            v.setText(f"{s.value()}%")
        if self._loading:
            return
        p = self._params()
        self.core.set_params(p)
        self.core.bypass = self.byp.isChecked()
        self.curve.set_sos(self.core.sos if not self.core.bypass else build_sos(PRESETS["Flat"], self.core.sr),
                           self.core.sr)
        self.cfg.update(params=p, bypass=self.core.bypass,
                        preset=next((n for n, b in self.preset_btns.items() if b.isChecked()), None))
        self._save()

    # ---- devices
    def rescan(self):
        if self.core.running:
            return self._say("Turn the enhancer off before rescanning.", True)
        try:
            import sounddevice as sd
            sd._terminate()
            sd._initialize()  # make PortAudio re-read the device list
            self.ins, self.outs, default = list_devices()
        except Exception as e:
            self.ins, self.outs, default = [], [], None
            self._say(f"Audio system unavailable: {e}", True)
        cable = next((n for n in self.ins if is_cable_out(n)), None)
        real = [n for n in self.outs if not is_cable_in(n)]
        self.cfg.setdefault("source", "auto")
        if self.cfg.get("output") not in real:
            self.cfg["output"] = default if default in real else (real[0] if real else None)
        self.src.set_items([("Auto · virtual cable", "auto")] + [(n, n) for n in self.ins], self.cfg["source"])
        self.dst.set_items([(n, n) for n in real], self.cfg["output"])
        self.cable = cable
        if cable:
            self.banner.setVisible(False)
        else:
            self.banner.setVisible(True)
            self.banner.setText(
                "No virtual cable found. Install the free <a style='color:#F2A93B' "
                "href='https://vb-audio.com/Cable/'>VB-Audio Virtual Cable</a> and restart Windows. "
                "Then, in the Routing tab, send an app to “CABLE Input” and it will be enhanced.")

    def _pick(self, which, value):
        if self.core.running:
            self._say("Turn the enhancer off to change devices.", True)
            return
        self.cfg[which] = value
        (self.src if which == "source" else self.dst).set_items(
            [("Auto · virtual cable", "auto")] + [(n, n) for n in self.ins] if which == "source"
            else [(n, n) for n in self.outs if not is_cable_in(n)], value)
        self._save()

    # ---- power / stability
    def _say(self, msg, bad=False):
        self.status.setStyleSheet(f"color: {FAULT if bad else TAPE};")
        self.status.setText(msg)

    def _start(self):
        src = self.cable if self.cfg["source"] == "auto" else self.cfg["source"]
        if not src:
            raise RuntimeError("No input source. Install a virtual cable first.")
        if not self.cfg.get("output"):
            raise RuntimeError("No output device selected.")
        self.core.start(find_index(src, "in"), find_index(self.cfg["output"], "out"))
        self._say(f"{src.split(' (')[0]}  →  {self.cfg['output'].split(' (')[0]}")

    def toggle_power(self):
        on = self.power.isChecked()
        self.cfg["power"] = on
        self._save()
        self.power.setText("ENHANCER ON" if on else "ENHANCER OFF")
        if not on:
            self.core.stop()
            self._say("Off. Anything routed to the cable is silent until you turn this on.", True)
            return
        try:
            self._start()
        except Exception as e:
            self._say(str(e), True)  # keep the switch on: the watchdog keeps retrying

    def watchdog(self):
        """Reconnect automatically if a device is unplugged or the stream dies."""
        if not self.power.isChecked() or self.core.running or time.time() < self._retry_at:
            return
        try:
            self._start()
        except Exception as e:
            self._retry_at = time.time() + 4
            self._say(f"Reconnecting… {e}", True)

    def shutdown(self):
        self.core.stop()


class Main(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("root")
        self.setWindowTitle("Patchbay")
        self.resize(1040, 640)
        self.setMinimumSize(880, 520)
        self.rules = self._load()
        self.rows, self.cards, self.devices = {}, {}, []

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(28, 24, 28, 18)
        root.setSpacing(18)
        head = QtWidgets.QHBoxLayout()
        brand = QtWidgets.QLabel("PATCHBAY")
        brand.setObjectName("brand")
        tag = QtWidgets.QLabel("Send each app to its own output")
        tag.setObjectName("tagline")
        head.addWidget(brand)
        head.addSpacing(14)
        head.addWidget(tag)
        head.addStretch()
        self.tabs = []
        for i, name in enumerate(("ROUTING", "ENHANCER")):
            b = QtWidgets.QPushButton(name)
            b.setObjectName("tab")
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setCursor(QtCore.Qt.PointingHandCursor)
            b.clicked.connect(lambda _=False, i=i: self.show_tab(i))
            head.addWidget(b)
            self.tabs.append(b)
        root.addLayout(head)

        routing = QtWidgets.QWidget()
        body = QtWidgets.QHBoxLayout(routing)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(28)
        self.enh = EnhancerPage()
        self.stack = QtWidgets.QStackedWidget()
        self.stack.addWidget(routing)
        self.stack.addWidget(self.enh)
        root.addWidget(self.stack, 1)
        self.app_list = self._column(body, "APPS MAKING SOUND", 3)
        self.out_list = self._column(body, "OUTPUTS", 1)

        foot = QtWidgets.QHBoxLayout()
        self.dot = QtWidgets.QLabel("●")
        self.state = QtWidgets.QLabel("Starting…")
        self.state.setObjectName("sub")
        reset = QtWidgets.QPushButton("Reset all routes")
        reset.setObjectName("ghost")
        reset.setCursor(QtCore.Qt.PointingHandCursor)
        reset.clicked.connect(self.reset_all)
        foot.addWidget(self.dot)
        foot.addWidget(self.state, 1)
        foot.addWidget(reset)
        root.addLayout(foot)

        self.engine = Engine(self.rules)
        self.engine.snapshot.connect(self.on_snapshot)
        self.engine.status.connect(self.on_status)
        self.engine.start()

    def show_tab(self, i):
        self.stack.setCurrentIndex(i)
        for j, b in enumerate(self.tabs):
            b.setChecked(j == i)

    def _column(self, parent, title, stretch):
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(10)
        h = QtWidgets.QLabel(title)
        h.setObjectName("section")
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        inner = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(inner)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(8)
        lay.addStretch()
        scroll.setWidget(inner)
        col.addWidget(h)
        col.addWidget(scroll, 1)
        parent.addLayout(col, stretch)
        return lay

    # persistence (atomic write so a crash can't corrupt the file)
    def _load(self):
        try:
            return json.loads(CONFIG.read_text("utf-8"))
        except Exception:
            return {}

    def _save(self):
        try:
            CONFIG.parent.mkdir(parents=True, exist_ok=True)
            tmp = CONFIG.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.rules, indent=2), "utf-8")
            tmp.replace(CONFIG)
        except OSError as e:
            self.on_status(f"Could not save routes: {e}", True)

    def set_route(self, exe, dev):
        if dev is None:
            self.rules.pop(exe, None)
            self.engine.clear(exe)
        else:
            self.rules[exe] = {"id": dev["id"], "name": dev["name"]}
        self._save()

    def reset_all(self):
        for exe in list(self.rules):
            self.set_route(exe, None)

    def on_status(self, msg, bad):
        self.dot.setStyleSheet(f"color: {FAULT if bad else VU};")
        self.state.setText(msg)

    def on_snapshot(self, devices, apps):
        self.devices = devices
        for exe in sorted(set(apps) | set(self.rules)):
            if exe not in self.rows:
                row = AppRow(exe, self.set_route)
                self.rows[exe] = row
                self.app_list.insertWidget(self.app_list.count() - 1, row)
        for exe in [e for e in self.rows if e not in apps and e not in self.rules]:
            self.rows.pop(exe).deleteLater()
        for exe, row in self.rows.items():
            row.refresh(apps.get(exe), self.rules.get(exe), devices)

        ids = {d["id"] for d in devices}
        for did in [i for i in self.cards if i not in ids]:
            self.cards.pop(did).deleteLater()
        default = next((d["id"] for d in devices if d["default"]), None)
        for d in devices:
            if d["id"] not in self.cards:
                self.cards[d["id"]] = OutputCard()
                self.out_list.insertWidget(self.out_list.count() - 1, self.cards[d["id"]])
        for i, d in enumerate(devices):
            routed = [self.rows[e].display for e in self.rows
                      if (self.rules.get(e, {}).get("id") or default) == d["id"] and e in apps]
            note = None
            if is_cable_in(d["name"]):  # tie the cable card to the enhancer's real state
                out = (self.enh.cfg.get("output") or "?").split(" (")[0]
                note = (f"Enhanced → {out}" if self.enh.core.running else
                        "Enhancer is off: apps sent here are silent" if routed else "Enhancer is off")
            self.cards[d["id"]].refresh(d, routed, note)
            self.out_list.insertWidget(i, self.cards[d["id"]])  # keep device order stable

    def closeEvent(self, e):
        self.engine.stop()
        self.enh.shutdown()
        super().closeEvent(e)


def main():
    if sys.platform != "win32":
        sys.exit("Patchbay runs on Windows 10/11 only.")
    app = QtWidgets.QApplication(sys.argv)
    app.setStyleSheet(QSS)
    w = Main()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
