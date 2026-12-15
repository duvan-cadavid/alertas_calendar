import logging
import logging.handlers
import os
import sys
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from PyQt6.QtCore import QObject, QThread, pyqtSignal
from PyQt6.QtWidgets import QApplication

from core.mic_volume import is_mic_muted
from core import system_audio

# ── Recorder logger ────────────────────────────────────────────────────────────
LOG_PATH = Path.home() / '.alertas_calendario' / 'recorder.log'
LOG_MAX_BYTES = 20 * 1024 * 1024
LOG_BACKUPS = 2   # recorder.log.1, recorder.log.2


def log_files() -> List[Path]:
    """Every existing recorder log file, oldest first (backups, then current)."""
    files = [LOG_PATH.with_name(f'{LOG_PATH.name}.{i}') for i in range(LOG_BACKUPS, 0, -1)]
    files.append(LOG_PATH)
    return [p for p in files if p.exists() and p.stat().st_size > 0]


def compact_ffmpeg_stderr(text: str) -> str:
    """Drop FFmpeg's per-second progress lines, keeping a sample of them.

    A 45-minute recording prints ~2,700 progress lines; logging them all made
    recorder.log reach 70 MB. The sample keeps the speed/fps trend (what showed
    that FFmpeg could not keep up in real time) at a tiny fraction of the size.
    """
    kept, progress = [], []
    for line in text.splitlines():
        if line.lstrip().startswith('frame=') or ('speed=' in line and 'time=' in line):
            progress.append(line.strip())
        else:
            kept.append(line)
    if progress:
        step = max(1, len(progress) // 20)
        sampled = progress[::step]
        if progress[-1] not in sampled:
            sampled.append(progress[-1])
        kept.append(f'-- {len(progress)} FFmpeg progress lines, {len(sampled)} sampled --')
        kept.extend(sampled)
    return '\n'.join(kept)

def _setup_logger() -> logging.Logger:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger('recorder')
    if not logger.handlers:
        logger.setLevel(logging.DEBUG)
        # Rotating, so a long-lived install never grows an unbounded file: the
        # bug report attaches the current file and its backups (every line).
        fh = logging.handlers.RotatingFileHandler(
            LOG_PATH, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS, encoding='utf-8')
        fh.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        logger.addHandler(fh)
    return logger

_log = _setup_logger()


class ScreenInfo:
    def __init__(self, index: int, name: str,
                 x: int, y: int, width: int, height: int, scale: float = 1.0):
        self.index = index
        self.name = name
        self.x = x           # physical pixels
        self.y = y           # physical pixels
        self.width = width   # physical pixels
        self.height = height # physical pixels
        self.scale = scale

    def label(self) -> str:
        scale_str = f'  ·  {self.scale:.0%} DPI' if self.scale != 1.0 else ''
        return f"Pantalla {self.index + 1} — {self.name}  ({self.width}×{self.height}{scale_str})"


def get_screens() -> List[ScreenInfo]:
    """Return screens with physical pixel dimensions and correct capture positions.

    Uses platform-native APIs so coordinates are correct for any multi-monitor
    setup regardless of DPI mix, resolution, or number of screens:
      - Linux X11:  xrandr --query  (matched by connector name, then by size)
      - Windows:    EnumDisplayMonitors via ctypes  (matched by physical size)
      - Fallback:   Qt geometry × devicePixelRatio (works for same-DPI setups)
    """
    qt_screens = QApplication.screens()
    if sys.platform == 'win32':
        phys_map = _win32_monitor_positions(qt_screens)
    else:
        phys_map = _xrandr_geometry(qt_screens)

    result = []
    for i, s in enumerate(qt_screens):
        g = s.geometry()
        ratio = s.devicePixelRatio()
        if i in phys_map:
            x, y, w, h = phys_map[i]
        else:
            # Fallback — works when all monitors share the same DPI ratio
            x = round(g.x() * ratio)
            y = round(g.y() * ratio)
            w = round(g.width() * ratio)
            h = round(g.height() * ratio)
        result.append(ScreenInfo(i, s.name() or f"Monitor {i + 1}", x, y, w, h, ratio))
    return result


def _xrandr_geometry(qt_screens: list) -> dict:
    """Map Qt screen index → (x, y, w, h) in X11 physical pixels via xrandr.

    Matching strategy (in order):
      1. Connector name — QScreen.name() matches the xrandr output name
         (DP-0, HDMI-1, eDP-1…).  Works even with identical resolutions.
      2. Physical resolution — fallback for systems where Qt names differ.
         Uses a 'used positions' set to avoid assigning the same monitor twice.
    """
    import re
    out: dict = {}
    try:
        r = subprocess.run(['xrandr', '--query'], capture_output=True, text=True, timeout=5)

        # connector_name → (x, y, w, h)
        by_name: dict = {}
        # (w, h) → list of (x, y, w, h)  — for the fallback
        by_size: dict = {}
        for m in re.finditer(
            r'^(\S+) connected(?: primary)? (\d+)x(\d+)\+(\d+)\+(\d+)',
            r.stdout, re.MULTILINE,
        ):
            name = m.group(1)
            w, h, x, y = int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5))
            by_name[name] = (x, y, w, h)
            by_size.setdefault((w, h), []).append((x, y, w, h))

        used_xy: set = set()
        for i, s in enumerate(qt_screens):
            g = s.geometry()
            ratio = s.devicePixelRatio()
            pw = round(g.width() * ratio)
            ph = round(g.height() * ratio)

            # Strategy 1: name match
            if s.name() in by_name:
                entry = by_name[s.name()]
                out[i] = entry
                used_xy.add(entry[:2])
                continue

            # Strategy 2: size match (skip already-assigned positions)
            for entry in by_size.get((pw, ph), []):
                if entry[:2] not in used_xy:
                    out[i] = entry
                    used_xy.add(entry[:2])
                    break

    except Exception:
        pass
    return out


def _win32_monitor_positions(qt_screens: list) -> dict:
    """Map Qt screen index → (x, y, w, h) in physical pixels via Win32.

    EnumDisplayMonitors returns MONITORINFO.rcMonitor in physical virtual-desktop
    coordinates — the same system gdigrab uses — regardless of per-monitor DPI.

    Matching strategy (in order of preference):
      1. By position (primary screen at 0,0; then by x,y coords)
         — avoids confusion when identical-resolution monitors exist
      2. By physical resolution fallback
    """
    import ctypes
    from ctypes import wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ('cbSize',    wintypes.DWORD),
            ('rcMonitor', wintypes.RECT),
            ('rcWork',    wintypes.RECT),
            ('dwFlags',   wintypes.DWORD),
        ]

    monitors: list = []

    def _cb(hMon, _hDC, _lpRect, _lParam):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        ctypes.windll.user32.GetMonitorInfoW(hMon, ctypes.byref(info))
        r = info.rcMonitor
        monitors.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True

    MonitorEnumProc = ctypes.WINFUNCTYPE(
        ctypes.c_bool,
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(wintypes.RECT),
        ctypes.c_void_p,
    )
    cb = MonitorEnumProc(_cb)   # keep alive until EnumDisplayMonitors returns
    try:
        ctypes.windll.user32.EnumDisplayMonitors(None, None, cb, None)
    except Exception:
        return {}

    out: dict = {}
    used: set = set()

    # Primary screen (0, 0) likely matches monitors[0], but not always.
    # Sort monitors by distance from (0, 0) to improve primary detection.
    monitors_sorted = sorted(enumerate(monitors),
                            key=lambda item: abs(item[1][0]) + abs(item[1][1]))

    for i, s in enumerate(qt_screens):
        g = s.geometry()
        ratio = s.devicePixelRatio()
        pw = round(g.width() * ratio)
        ph = round(g.height() * ratio)

        # For primary screen (i==0), try to match (0, 0) position first
        if i == 0:
            for j, (x, y, w, h) in monitors_sorted:
                if j not in used and x == 0 and y == 0 and w == pw and h == ph:
                    out[i] = (x, y, w, h)
                    used.add(j)
                    _log.debug('Primary screen: matched by position (0,0)')
                    break
            if i in out:
                continue

        # Fallback: match by position (x, y) + resolution for consistency
        # This keeps the virtual desktop layout stable across reconnections
        qt_x = round(g.x() * ratio)
        qt_y = round(g.y() * ratio)
        for j, (x, y, w, h) in enumerate(monitors):
            if j not in used and w == pw and h == ph:
                # Prefer position match if available
                if x == qt_x and y == qt_y:
                    out[i] = (x, y, w, h)
                    used.add(j)
                    _log.debug(f'Screen {i}: matched by position ({x},{y})')
                    break

        # Last resort: match by resolution only
        if i not in out:
            for j, (x, y, w, h) in enumerate(monitors):
                if j not in used and w == pw and h == ph:
                    out[i] = (x, y, w, h)
                    used.add(j)
                    _log.warning(f'Screen {i}: matched by resolution only (position mismatch)')
                    break

    return out


def _get_ffmpeg_exe() -> str:
    """Return the ffmpeg executable, preferring the bundled copy on Windows.

    The Windows installer places ffmpeg.exe in {app}\\bin\\ and adds that
    directory to the system PATH — but the PATH update doesn't propagate to
    the installer's own child processes (the app itself when launched by the
    installer).  Checking the bundled path first avoids that race.
    """
    if sys.platform == 'win32':
        bundled = os.path.join(os.path.dirname(sys.executable), 'bin', 'ffmpeg.exe')
        if os.path.isfile(bundled):
            return bundled
    return 'ffmpeg'


def ffmpeg_available() -> bool:
    try:
        subprocess.run([_get_ffmpeg_exe(), '-version'], capture_output=True, timeout=5)
        return True
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


AudioDevice = Tuple[str, str]   # (ffmpeg_device_id, display_name)


def _mic_key(name: str) -> str:
    """Normalise a dshow name: Windows adds/drops a "N- " prefix inside the
    parentheses (e.g. "Mic (2- Logi USB Headset)") as devices are re-enumerated."""
    import re
    return re.sub(r'\(\s*\d+\s*-\s*', '(', name or '').strip().lower()


def resolve_mic_id(saved_id: str, mics: List[AudioDevice]) -> str:
    """Map a saved mic id to a currently available device id.

    Exact match first, then match ignoring the "N- " prefix, then the first
    available mic. Returns '' only when no microphone exists at all.
    """
    for did, _ in mics:
        if did == saved_id:
            return did
    key = _mic_key(saved_id)
    if key:
        for did, _ in mics:
            if _mic_key(did) == key:
                return did
    return mics[0][0] if mics else ''


def get_audio_devices() -> Tuple[List[AudioDevice], List[AudioDevice]]:
    """Returns (mic_list, system_audio_list) — each item is (device_id, display_name)."""
    if sys.platform == 'win32':
        return _windows_devices()
    return _pulse_devices()


def _windows_devices() -> Tuple[List[AudioDevice], List[AudioDevice]]:
    """Enumerate audio devices on Windows via DirectShow.

    Uses dshow because the bundled FFmpeg essentials build does not include
    WASAPI support.  Handles both FFmpeg ≤7 format (section headers) and the
    FFmpeg 8.x format where devices appear as `"Name" (audio)` on one line.
    """
    import re
    mics: List[AudioDevice] = []
    sys_devs: List[AudioDevice] = []

    ffmpeg = _get_ffmpeg_exe()
    _log.info('=== _windows_devices() start ===')
    _log.info('ffmpeg exe: %s', ffmpeg)

    keywords = ('mix', 'stereo', 'loopback', 'what u hear', 'wave out')

    def _classify(name: str):
        if any(k in name.lower() for k in keywords):
            _log.info('dshow sys audio: %r', name)
            sys_devs.append((name, f'🔊 {name}'))
        else:
            _log.info('dshow mic: %r', name)
            mics.append((name, f'🎙 {name}'))

    try:
        dshow_cmd = [ffmpeg, '-list_devices', 'true', '-f', 'dshow', '-i', 'dummy']
        _log.info('dshow cmd: %s', dshow_cmd)
        r = subprocess.run(
            dshow_cmd,
            capture_output=True, text=True, timeout=10,
            encoding='utf-8', errors='replace',
        )
        _log.info('dshow returncode: %d', r.returncode)
        _log.info('dshow stderr:\n%s', r.stderr)

        # FFmpeg 8.x: `[...] "Name" (audio)` or `[...] "Name" (video)` on one line.
        # FFmpeg ≤7: section header `DirectShow audio devices`, then `  "Name"` lines.
        in_audio_section = False
        for line in r.stderr.splitlines():
            low = line.lower()
            if 'alternative name' in low:
                continue

            # FFmpeg 8.x — explicit (audio) / (video) tag on the same line
            m8 = re.search(r'"([^"]+)"\s+\(audio\)', line)
            if m8:
                name = m8.group(1).strip()
                if name and not name.startswith('@'):
                    _classify(name)
                continue
            if re.search(r'"[^"]+"\s+\(video\)', line):
                continue  # skip video devices

            # FFmpeg ≤7 — section headers
            if 'directshow audio' in low:
                in_audio_section = True
                continue
            if 'directshow video' in low:
                in_audio_section = False
                continue

            # FFmpeg ≤7 — device line inside audio section
            if in_audio_section:
                m7 = re.search(r'"([^"@][^"]*)"', line)
                if m7:
                    name = m7.group(1).strip()
                    if name:
                        _classify(name)

    except Exception as exc:
        _log.exception('dshow enumeration failed: %s', exc)

    _log.info('dshow result — mics: %d, sys: %d', len(mics), len(sys_devs))
    _log.info('=== _windows_devices() end ===')
    return mics, sys_devs


def _pulse_devices() -> Tuple[List[AudioDevice], List[AudioDevice]]:
    """Enumerate PulseAudio/PipeWire sources on Linux with friendly names."""
    mics: List[AudioDevice] = []
    sys_devs: List[AudioDevice] = []
    try:
        r = subprocess.run(
            ['pactl', 'list', 'sources'],
            capture_output=True, text=True, timeout=8,
        )
        dev_name: Optional[str] = None
        dev_desc: Optional[str] = None
        dev_state: Optional[str] = None

        for line in r.stdout.splitlines():
            s = line.strip()
            if s.startswith('Name:'):
                dev_name = s.split(':', 1)[1].strip()
            elif s.startswith('Description:'):
                dev_desc = s.split(':', 1)[1].strip()
            elif s.startswith('State:'):
                dev_state = s.split(':', 1)[1].strip()

            # Each source block ends when we have all three fields
            if dev_name and dev_desc and dev_state is not None:
                # Skip null/virtual sinks and suspended devices
                skip_keywords = ('auto_null', 'null-sink', 'dummy')
                if (dev_state != 'SUSPENDED'
                        and not any(k in dev_name.lower() for k in skip_keywords)):
                    label = dev_desc  # human-readable
                    if 'monitor' in dev_name.lower():
                        sys_devs.append((dev_name, f"🔊 {label}"))
                    else:
                        mics.append((dev_name, f"🎙 {label}"))
                dev_name = dev_desc = dev_state = None

    except Exception:
        pass

    # Fallback: if pactl failed or found nothing, offer system default
    if not mics:
        mics.append(('default', '🎙 Micrófono predeterminado del sistema'))
    if not sys_devs:
        sys_devs.append(('default.monitor', '🔊 Audio del sistema (monitor predeterminado)'))

    return mics, sys_devs


# ── FFmpeg stderr parser ──────────────────────────────────────────────────────

_VERSION_PREFIXES = (
    'ffmpeg version', 'built with', 'configuration:', 'copyright',
    'libav', 'libsw', 'libpost', 'lib',
)

def _ffmpeg_error(stderr: str) -> str:
    """Return only the meaningful error lines from FFmpeg stderr output."""
    all_lines = [l.strip() for l in stderr.splitlines() if l.strip()]
    # Keep lines that are NOT version/library info
    error_lines = [
        l for l in all_lines
        if not any(l.lower().startswith(p) for p in _VERSION_PREFIXES)
    ]
    # If nothing survived filtering, fall back to all lines
    if not error_lines:
        error_lines = all_lines
    return '\n'.join(error_lines) if error_lines else 'Sin detalles de FFmpeg.'


# Seconds FFmpeg gets to finalize after 'q' before it is killed. Generous
# because an overloaded encoder has a long queue of frames to flush.
_GRACEFUL_STOP_TIMEOUT = 60

# Capture load. The original 30 fps / preset fast could not be sustained on
# modest Windows PCs (speed=0.044x in PQR 1363); a meeting screen recording is
# fine at 15 fps and 'veryfast' costs far less CPU at the same CRF.
_CAPTURE_FPS = '15'
_X264_PRESET = 'veryfast'


# ── Segment thread ────────────────────────────────────────────────────────────

class _SegmentThread(QThread):
    done = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, cmd: List[str], output: str, parent=None,
                 mic: Optional[str] = None, muted: bool = False,
                 post_process: Optional[Callable[[bool], None]] = None):
        super().__init__(parent)
        self._post_process = post_process
        self._cmd = cmd
        self._output = output
        self._proc: Optional[subprocess.Popen] = None
        self._stopping = False
        self._killed = False
        self._mic = mic
        self._muted = muted
        self._stdin_lock = threading.Lock()

    def run(self):
        try:
            kwargs = {}
            if sys.platform == 'win32':
                # Prevent FFmpeg from opening a visible console window
                kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
            self._proc = subprocess.Popen(
                self._cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **kwargs,
            )

            # Read stderr in a background thread to prevent pipe-buffer
            # deadlock — keeping stdin OPEN so stop() can send 'q' later.
            # communicate() would close stdin immediately, making 'q' impossible.
            buf: List[bytes] = []
            def _read_stderr():
                try:
                    for chunk in iter(lambda: self._proc.stderr.read(4096), b''):
                        buf.append(chunk)
                except Exception:
                    pass
            reader = threading.Thread(target=_read_stderr, daemon=True)
            reader.start()

            if self._mic:
                threading.Thread(target=self._watch_mute, daemon=True).start()

            # stop() may have run before Popen returned (self._proc was None then),
            # so its 'q' went nowhere and FFmpeg would record forever.
            if self._stopping:
                _log.warning('stop() arrived before FFmpeg was spawned; sending q now')
                try:
                    with self._stdin_lock:
                        self._proc.stdin.write(b'q')
                        self._proc.stdin.flush()
                        self._proc.stdin.close()
                except Exception:
                    pass

            self._proc.wait()           # blocks until FFmpeg exits
            reader.join(timeout=3)
            stderr_bytes = b''.join(buf)
            rc = self._proc.returncode
            stderr_text = stderr_bytes.decode(errors='replace').strip()

            _log.info('FFmpeg segment finished — rc=%d stopping=%s file_ok=%s',
                      rc, self._stopping,
                      os.path.exists(self._output) and os.path.getsize(self._output) > 0)
            _log.info('FFmpeg stderr:\n%s', compact_ffmpeg_stderr(stderr_text))

            # 0 = natural end, 255 = received 'q', negative = killed
            normal_exit = rc in (0, 255) or self._stopping
            file_ok = os.path.exists(self._output) and os.path.getsize(self._output) > 0

            if self._post_process:
                try:
                    # e.g. stop loopback capture and mix it in when ok
                    self._post_process(file_ok and normal_exit)
                except Exception:
                    _log.exception('segment post-process failed')

            if file_ok and normal_exit:
                self.done.emit(self._output)
            elif not file_ok:
                self.error.emit('FFmpeg no pudo iniciar la grabación:\n\n'
                                + _ffmpeg_error(stderr_text))
            else:
                # FFmpeg died on its own (not stopped by us, rc not 0/255). No
                # signal used to be emitted, leaving the recorder state stuck.
                _log.error('FFmpeg exited unexpectedly (rc=%s) without a stop request', rc)
                self.error.emit('FFmpeg terminó inesperadamente durante la grabación '
                                f'(código {rc}).')
        except FileNotFoundError:
            if self._post_process:
                self._post_process(False)
            _log.error('ffmpeg not found: %s', self._cmd[0])
            self.error.emit(
                'FFmpeg no está instalado o no está en el PATH.\n'
                'Descárgalo desde https://ffmpeg.org/download.html'
            )
        except Exception as e:
            self.error.emit(str(e))

    def _watch_mute(self):
        """Mirror the OS/headset mute state onto the FFmpeg mic stream.

        The OS mute does not always silence what FFmpeg captures (headset
        buttons, dshow), so the 'volume@mic' filter is toggled live through
        FFmpeg's interactive stdin command ('c').
        """
        while not self._stopping and self._proc.poll() is None:
            time.sleep(0.3)
            muted = is_mic_muted(self._mic)
            if muted == self._muted:
                continue
            self._muted = muted
            _log.info('Mic mute changed → %s', muted)
            with self._stdin_lock:
                if self._stopping or self._proc.poll() is not None:
                    return
                try:
                    self._proc.stdin.write(
                        b'c' + f'volume@mic -1 volume {0 if muted else 1}\n'.encode())
                    self._proc.stdin.flush()
                except Exception:
                    return

    def stop(self):
        """Ask FFmpeg to finish WITHOUT blocking the caller (the UI thread).

        The graceful 'q' + wait + kill sequence runs in a helper thread; the
        segment's run() loop emits done/error once the process exits. On a
        machine where FFmpeg cannot keep up (speed << 1x) finalizing can take
        long, and blocking the UI here froze the window (PQR 1363).
        """
        self._stopping = True
        if self._proc and self._proc.poll() is None:
            threading.Thread(target=self._stop_worker, daemon=True).start()

    def _stop_worker(self):
        try:
            # Send 'q' — FFmpeg stops gracefully and writes the final atoms
            with self._stdin_lock:
                self._proc.stdin.write(b'q')
                self._proc.stdin.flush()
                self._proc.stdin.close()
            self._proc.wait(timeout=_GRACEFUL_STOP_TIMEOUT)
        except Exception:
            _log.warning('FFmpeg did not stop in %ds — killing it; the '
                         'fragmented mp4 stays recoverable.', _GRACEFUL_STOP_TIMEOUT)
            self._killed = True
            try:
                self._proc.kill()
            except Exception:
                pass


# ── Concat thread ─────────────────────────────────────────────────────────────

class _ConcatThread(QThread):
    done = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, segments: List[str], output: str,
                 tmp: tempfile.TemporaryDirectory, parent=None):
        super().__init__(parent)
        self._segments = segments
        self._output = output
        self._tmp = tmp

    def _save_segments(self) -> str:
        """Copy the raw segments next to the output so nothing is lost."""
        try:
            base = os.path.splitext(self._output)[0]
            for i, seg in enumerate(self._segments, 1):
                shutil.copy2(seg, f'{base}_parte{i}.mp4')
            return os.path.dirname(self._output)
        except Exception:
            return ''

    def run(self):
        try:
            if len(self._segments) == 1:
                # Re-mux with faststart so the moov atom is at the front.
                # shutil.copy2 would preserve a potentially unplayable file.
                cmd = [
                    _get_ffmpeg_exe(), '-y', '-i', self._segments[0],
                    '-c', 'copy', '-movflags', '+faststart',
                    self._output,
                ]
            else:
                list_path = os.path.join(self._tmp.name, 'list.txt')
                with open(list_path, 'w', encoding='utf-8') as f:
                    for seg in self._segments:
                        f.write(f"file '{seg}'\n")
                cmd = [
                    _get_ffmpeg_exe(), '-y',
                    '-f', 'concat', '-safe', '0', '-i', list_path,
                    '-c', 'copy', '-movflags', '+faststart',
                    self._output,
                ]
            extra = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
            r = subprocess.run(cmd, capture_output=True, timeout=600, **extra)
            if r.returncode != 0:
                # A segment may be truncated (FFmpeg had to be killed): retry
                # tolerating damaged packets so the meeting is not lost.
                _log.warning('concat failed, retrying tolerant: %s',
                             r.stderr.decode(errors='replace')[-300:])
                tolerant = cmd[:2] + ['-err_detect', 'ignore_err', '-fflags', '+discardcorrupt+genpts'] + cmd[2:]
                r = subprocess.run(tolerant, capture_output=True, timeout=600, **extra)
            if r.returncode != 0:
                saved = self._save_segments()
                raise RuntimeError(
                    'No se pudo unir la grabación.'
                    + (f'\nLos fragmentos quedaron guardados en:\n{saved}' if saved else '')
                    + '\n\n' + r.stderr.decode(errors='replace')[-300:])
            self.done.emit(self._output)
        except Exception as e:
            self.error.emit(str(e))
        finally:
            try:
                self._tmp.cleanup()
            except Exception:
                pass


# ── ScreenRecorder ────────────────────────────────────────────────────────────

class ScreenRecorder(QObject):
    recording_started = pyqtSignal()
    paused = pyqtSignal()
    resumed = pyqtSignal()
    finished = pyqtSignal(str)   # final mp4 path
    error = pyqtSignal(str)
    notice = pyqtSignal(str)     # non-fatal warning for the user

    def __init__(self, parent=None):
        super().__init__(parent)
        self._loopback = None
        self._loopback_warned = False
        self._segments: List[str] = []
        self._seg_thread: Optional[_SegmentThread] = None
        self._concat_thread: Optional[_ConcatThread] = None
        self._screen: Optional[ScreenInfo] = None
        self._mic: Optional[str] = None
        self._sys: Optional[str] = None
        self._out: str = ''
        self._tmp: Optional[tempfile.TemporaryDirectory] = None
        self._seg_idx = 0
        self._finishing = False
        self._state = 'idle'   # idle | recording | pausing | paused | stopping

    @property
    def state(self) -> str:
        return self._state

    # ── Public API ────────────────────────────────────────────────

    def start(self, screen: ScreenInfo, output: str,
              mic: Optional[str] = None, sys_audio: Optional[str] = None):
        if self._state != 'idle':
            return
        self._screen = screen
        self._out = output
        self._mic = mic
        self._sys = sys_audio
        self._tmp = tempfile.TemporaryDirectory()
        self._segments = []
        self._seg_idx = 0
        self._finishing = False
        self._state = 'recording'
        self._loopback_warned = False
        self._launch_segment()
        self.recording_started.emit()
        if self._loopback_warned:
            self.notice.emit('No se pudo capturar el audio del sistema: '
                             'se grabará solo el micrófono.')

    def pause(self):
        if self._state != 'recording':
            return
        self._state = 'pausing'
        if self._seg_thread:
            self._seg_thread.stop()

    def resume(self):
        if self._state != 'paused':
            return
        self._state = 'recording'
        self._launch_segment()
        self.resumed.emit()

    def stop(self):
        if self._state == 'idle':
            return
        if self._state == 'pausing':
            # pause() already asked the segment to stop, so its done/error signal
            # is guaranteed to arrive (possibly still queued although the thread
            # is no longer running). _on_segment_done() finishes in 'stopping';
            # finishing here would concat without that last segment.
            self._state = 'stopping'
        elif self._state == 'recording':
            self._state = 'stopping'
            if self._seg_thread and self._seg_thread.isRunning():
                self._seg_thread.stop()
            else:
                self._finish()
        elif self._state == 'paused':
            self._state = 'stopping'
            self._finish()

    # ── Internal ──────────────────────────────────────────────────

    def _launch_segment(self):
        self._seg_idx += 1
        path = os.path.join(self._tmp.name, f'seg_{self._seg_idx:04d}.mp4')
        # Start muted if the mic is already muted so no audio leaks before the
        # watcher's first poll.
        muted = bool(self._mic) and is_mic_muted(self._mic)
        # Windows without a dshow loopback device: capture system audio with
        # WASAPI loopback in parallel and mix it into the segment when done.
        loopback = None
        if sys.platform == 'win32' and not self._sys:
            cap = system_audio.SystemAudioCapture(path + '.sys.wav')
            if cap.start():
                loopback = cap
            else:
                self._loopback_warned = True
        post = None
        if loopback is not None:
            def post(ok, cap=loopback, seg=path, has_mic=bool(self._mic)):
                cap.stop()
                if ok:
                    system_audio.mix_into_segment(_get_ffmpeg_exe(), seg,
                                                  cap.wav_path, has_mic)
                try:
                    os.remove(cap.wav_path)
                except OSError:
                    pass
        self._seg_thread = _SegmentThread(self._build_cmd(path, muted), path, self,
                                          mic=self._mic, muted=muted,
                                          post_process=post)
        self._seg_thread.done.connect(self._on_segment_done)
        self._seg_thread.error.connect(self._on_segment_error)
        self._seg_thread.start()

    def _on_segment_done(self, path: str):
        self._segments.append(path)
        s = self._state
        if s == 'pausing':
            self._state = 'paused'
            self.paused.emit()
        elif s == 'stopping':
            self._finish()

    def _on_segment_error(self, msg: str):
        """A segment failed: never leave the recorder stuck in recording/stopping.

        Earlier segments (after a pause/resume) are kept and finalized so the
        meeting is not lost; otherwise the state returns to idle.
        """
        _log.error('Segment error in state=%s (segments so far=%d): %s',
                   self._state, len(self._segments), msg)
        if self._state == 'idle' or self._finishing:
            return
        if self._segments:
            self._state = 'stopping'
            self._finish()
            return
        self._state = 'idle'
        if self._tmp is not None:
            try:
                self._tmp.cleanup()
            except Exception:
                pass
            self._tmp = None
        self.error.emit(msg)

    def _finish(self):
        if self._finishing:
            _log.warning('_finish() called twice; ignoring the second call')
            return
        if not self._segments:
            self.error.emit('No se grabó ningún segmento.')
            self._state = 'idle'
            return
        self._finishing = True
        tmp = self._tmp
        self._tmp = None
        self._concat_thread = _ConcatThread(self._segments, self._out, tmp, self)
        self._concat_thread.done.connect(self._on_concat_done)
        self._concat_thread.error.connect(self._on_concat_error)
        self._concat_thread.start()

    def _on_concat_done(self, path: str):
        self._finishing = False
        self._state = 'idle'
        self.finished.emit(path)

    def _on_concat_error(self, msg: str):
        self._finishing = False
        self._state = 'idle'
        self.error.emit(msg)

    def _build_cmd(self, output: str, muted: bool = False) -> List[str]:
        s = self._screen
        cmd = [_get_ffmpeg_exe(), '-y']

        _log.info('=== _build_cmd ===')
        _log.info('Recording screen: index=%d, name=%r, position=(%d,%d), size=%dx%d, scale=%.0f%%',
                  s.index, s.name, s.x, s.y, s.width, s.height, s.scale * 100)

        if sys.platform == 'win32':
            cmd += [
                '-f', 'gdigrab',
                '-offset_x', str(s.x), '-offset_y', str(s.y),
                '-video_size', f'{s.width}x{s.height}',
                '-framerate', _CAPTURE_FPS, '-i', 'desktop',
            ]
            _log.info('Windows gdigrab: offset=(%d,%d), size=%dx%d',
                      s.x, s.y, s.width, s.height)
        else:
            disp = os.environ.get('DISPLAY', ':0.0')
            cmd += [
                '-f', 'x11grab',
                '-video_size', f'{s.width}x{s.height}',
                '-framerate', _CAPTURE_FPS,
                '-i', f'{disp}+{s.x},{s.y}',
            ]
            _log.info('X11 x11grab: display=%s, offset=(%d,%d), size=%dx%d',
                      disp, s.x, s.y, s.width, s.height)

        audio_n = 0
        if self._mic:
            if sys.platform == 'win32':
                # dshow — bundled FFmpeg essentials does not include WASAPI
                cmd += ['-f', 'dshow', '-i', f'audio={self._mic}']
            else:
                cmd += ['-f', 'pulse', '-i', self._mic]
            audio_n += 1
        if self._sys:
            if sys.platform == 'win32':
                # dshow — Stereo Mix or similar loopback device from dshow enumeration
                cmd += ['-f', 'dshow', '-i', f'audio={self._sys}']
            else:
                cmd += ['-f', 'pulse', '-i', self._sys]
            audio_n += 1

        # yuv420p  → required by WhatsApp, Android, iOS and all hardware decoders.
        #            Screen capture defaults to yuv444p which Chrome plays but
        #            mobile devices show as black video.
        # baseline → H.264 Baseline profile: widest device compatibility.
        # level 4.0 → supports up to 1080p30; accepted by all WhatsApp clients.
        # scale with force_original_aspect_ratio + pad ensures even dimensions
        # (H.264 requires width and height divisible by 2).
        cmd += [
            '-vf', 'scale=1280:720:force_original_aspect_ratio=decrease,'
                   'pad=1280:720:(ow-iw)/2:(oh-ih)/2',
            '-c:v', 'libx264',
            '-profile:v', 'baseline',
            '-level:v', '4.0',
            '-pix_fmt', 'yuv420p',
            '-crf', '28',
            '-preset', _X264_PRESET,
        ]

        mic_vol = f'volume@mic={0 if muted else 1}'
        if audio_n == 2:
            cmd += [
                '-filter_complex', f'[1:a]{mic_vol}[m];[m][2:a]amix=inputs=2:duration=first:dropout_transition=2[aout]',
                '-map', '0:v', '-map', '[aout]',
                '-c:a', 'aac', '-b:a', '128k',
            ]
        elif audio_n == 1:
            if self._mic:
                cmd += ['-af', mic_vol]
            cmd += ['-c:a', 'aac', '-b:a', '128k']
        else:
            cmd += ['-an']

        # Fragmented mp4: the moov is written up front and every ~2 s a
        # fragment is flushed, so a segment is playable/recoverable even if
        # FFmpeg is killed or crashes. _ConcatThread remuxes it to a regular
        # faststart mp4 at the end.
        cmd += ['-movflags', '+frag_keyframe+empty_moov+default_base_moof',
                '-frag_duration', '2000000']

        cmd.append(output)
        _log.info('mic=%r  sys_audio=%r', self._mic, self._sys)
        _log.info('ffmpeg cmd: %s', ' '.join(cmd))
        return cmd
