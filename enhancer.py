"""
Patchbay enhancer core: virtual-cable input -> EQ / bass / clarity / surround /
loudness / limiter -> real output device.  No GUI code in here.
"""
import threading

import numpy as np
from scipy.signal import sosfilt, sosfreqz

BANDS = (60, 170, 400, 1000, 2400, 6000, 10000, 16000)
PRESETS = {
    "Flat":   dict(eq=[0] * 8,                      clarity=0,  bass=0,  surround=0,  boost=0),
    "Music":  dict(eq=[3, 2, 0, -1, 0, 2, 3, 2],    clarity=40, bass=30, surround=20, boost=30),
    "Movie":  dict(eq=[4, 3, 0, 0, 1, 2, 2, 1],     clarity=30, bass=50, surround=60, boost=40),
    "Voice":  dict(eq=[-4, -2, 1, 3, 3, 1, 0, -2],  clarity=50, bass=0,  surround=0,  boost=30),
    "Bass+":  dict(eq=[6, 4, 1, 0, 0, 0, 1, 1],     clarity=10, bass=70, surround=10, boost=30),
}
DEFAULT = dict(PRESETS["Music"])


# ---------------------------------------------------------------- filters --
def _biquad(kind, f0, gain_db, fs, q=1.0):
    """RBJ cookbook biquad -> one normalised SOS row."""
    A = 10 ** (gain_db / 40)
    w = 2 * np.pi * min(f0, fs * 0.45) / fs
    c, s = np.cos(w), np.sin(w)
    if kind == "peak":
        al = s / (2 * q)
        b = [1 + al * A, -2 * c, 1 - al * A]
        a = [1 + al / A, -2 * c, 1 - al / A]
    else:
        sq = 2 * np.sqrt(A) * (s / 2 * np.sqrt(2))  # shelf slope S = 1
        if kind == "low":
            b = [A * ((A + 1) - (A - 1) * c + sq), 2 * A * ((A - 1) - (A + 1) * c),
                 A * ((A + 1) - (A - 1) * c - sq)]
            a = [(A + 1) + (A - 1) * c + sq, -2 * ((A - 1) + (A + 1) * c),
                 (A + 1) + (A - 1) * c - sq]
        else:
            b = [A * ((A + 1) + (A - 1) * c + sq), -2 * A * ((A - 1) + (A + 1) * c),
                 A * ((A + 1) + (A - 1) * c - sq)]
            a = [(A + 1) - (A - 1) * c + sq, 2 * ((A - 1) - (A + 1) * c),
                 (A + 1) - (A - 1) * c - sq]
    return np.array([b[0] / a[0], b[1] / a[0], b[2] / a[0], 1.0, a[1] / a[0], a[2] / a[0]])


def build_sos(p, fs):
    """8 EQ bands + bass low-shelf + clarity high-shelf = 10 sections."""
    rows = [_biquad("peak", f, g, fs) for f, g in zip(BANDS, p["eq"])]
    rows.append(_biquad("low", 90, p["bass"] / 100 * 10, fs))
    rows.append(_biquad("high", 5000, p["clarity"] / 100 * 8, fs))
    return np.array(rows)


def response_db(sos, fs, freqs):
    _, h = sosfreqz(sos, worN=freqs, fs=fs)
    return 20 * np.log10(np.maximum(np.abs(h), 1e-6))


def limit(y, knee=0.7):
    """Linear below the knee, smooth saturation to +-1 above it (never clips)."""
    a = np.abs(y)
    over = a > knee
    if over.any():
        y = y.copy()
        y[over] = np.sign(y[over]) * (knee + (1 - knee) * np.tanh((a[over] - knee) / (1 - knee)))
    return y


# ------------------------------------------------------------------- fifo --
class Fifo:
    """Stereo ring buffer joining the two device clocks, with latency trimming."""

    def __init__(self, sr):
        self.cap, self.sr = sr, sr  # one second
        self.buf = np.zeros((self.cap, 2), np.float32)
        self.r = self.n = 0
        self.primed = False  # jitter buffer: wait for ~30 ms before playing
        self.lock = threading.Lock()

    def write(self, x):
        with self.lock:
            x = x[-self.cap:]
            k = len(x)
            if self.n + k > self.cap:  # overflow: drop the oldest audio
                drop = self.n + k - self.cap
                self.r, self.n = (self.r + drop) % self.cap, self.n - drop
            idx = (self.r + self.n + np.arange(k)) % self.cap
            self.buf[idx] = x
            self.n += k

    def read(self, frames):
        with self.lock:
            if self.n > 0.12 * self.sr:  # drifted too far behind: jump to ~40 ms
                skip = self.n - int(0.04 * self.sr)
                self.r, self.n = (self.r + skip) % self.cap, self.n - skip
            if not self.primed:
                if self.n < int(0.03 * self.sr):
                    return np.zeros((frames, 2), np.float32)
                self.primed = True
            k = min(frames, self.n)
            if k < frames:  # ran dry: play what we have, then re-buffer
                self.primed = False
            idx = (self.r + np.arange(k)) % self.cap
            out = np.zeros((frames, 2), np.float32)
            out[:k] = self.buf[idx]
            self.r, self.n = (self.r + k) % self.cap, self.n - k
            return out


# ------------------------------------------------------------------- core --
class Core:
    def __init__(self):
        self.sr, self.bypass, self.peak = 48000, False, 0.0
        self.params = dict(DEFAULT)
        self.sos = build_sos(self.params, self.sr)
        self.zi = np.zeros((len(self.sos), 2, 2))
        self.width, self.gain = 1.0, 1.0
        self.fifo = Fifo(self.sr)
        self.i = self.o = None

    # -- parameters (safe to call from the GUI thread while streaming)
    def set_params(self, p):
        self.params = dict(p)
        self.width = 1.0 + p["surround"] / 100 * 0.8
        self.gain = 10 ** (p["boost"] / 100 * 9 / 20)
        self.sos = build_sos(p, self.sr)

    # -- audio callbacks
    def _in(self, indata, frames, t, status):
        self.fifo.write(indata)

    def _out(self, outdata, frames, t, status):
        x = self.fifo.read(frames)
        if self.bypass:
            y = x
        else:
            y, self.zi = sosfilt(self.sos, x, axis=0, zi=self.zi)
            if self.width != 1.0:
                m, s = (y[:, 0] + y[:, 1]) / 2, (y[:, 0] - y[:, 1]) / 2 * self.width
                y = np.stack((m + s, m - s), axis=1)
            y = limit(y * self.gain)
        outdata[:] = y
        self.peak = float(np.abs(y).max()) if frames else 0.0

    # -- lifecycle
    @property
    def running(self):
        return bool(self.i and self.o and self.i.active and self.o.active)

    def start(self, in_idx, out_idx):
        import sounddevice as sd  # imported late so the DSP stays testable anywhere
        self.stop()
        self.sr = int(sd.query_devices(out_idx)["default_samplerate"])
        self.fifo, self.zi = Fifo(self.sr), np.zeros((10, 2, 2))
        self.set_params(self.params)
        try:
            ex = sd.WasapiSettings(auto_convert=True)  # let Windows resample the cable
        except Exception:
            ex = None
        kw = dict(samplerate=self.sr, channels=2, dtype="float32", extra_settings=ex)
        self.i = sd.InputStream(device=in_idx, callback=self._in, **kw)
        self.o = sd.OutputStream(device=out_idx, callback=self._out, **kw)
        try:
            self.i.start()
            self.o.start()
        except Exception:
            self.stop()
            raise

    def stop(self):
        for s in (self.i, self.o):
            try:
                if s:
                    s.stop()
                    s.close()
            except Exception:
                pass
        self.i = self.o = None
        self.peak = 0.0


# ---------------------------------------------------------------- devices --
def list_devices():
    """-> (inputs, outputs, default_output_name); lists of device names (WASAPI)."""
    import sounddevice as sd
    host = next((i for i, h in enumerate(sd.query_hostapis()) if "WASAPI" in h["name"]), None)
    devs = [d for d in sd.query_devices() if host is None or d["hostapi"] == host]
    ins = [d["name"] for d in devs if d["max_input_channels"] > 0]
    outs = [d["name"] for d in devs if d["max_output_channels"] > 0]
    try:
        default = sd.query_devices(kind="output")["name"]
    except Exception:
        default = outs[0] if outs else None
    return ins, outs, default


def find_index(name, kind):
    import sounddevice as sd
    host = next((i for i, h in enumerate(sd.query_hostapis()) if "WASAPI" in h["name"]), None)
    key = "max_input_channels" if kind == "in" else "max_output_channels"
    for i, d in enumerate(sd.query_devices()):
        if d["name"] == name and d[key] > 0 and (host is None or d["hostapi"] == host):
            return i
    raise RuntimeError(f"Device not found: {name}")


def is_cable_out(name):
    return "cable output" in name.lower()


def is_cable_in(name):
    return "cable input" in name.lower()
