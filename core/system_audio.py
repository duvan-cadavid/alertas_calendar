"""System-audio (loopback) capture for Windows.

Why this exists
---------------
The FFmpeg "essentials" build bundled on Windows has no WASAPI input and most
PCs expose no "Stereo Mix" dshow device, so the remote participant's voice
(what comes out of the speakers/headset) was never recorded: it only reached
the microphone through speaker echo, which sounded very quiet (PQR 1720).

Approach
--------
WASAPI loopback through the optional ``pyaudiowpatch`` package (a PyAudio fork,
Windows only, ~100 KB wheel, no numpy). For every recording segment a
``SystemAudioCapture`` writes a parallel PCM WAV; when the segment ends,
``mix_into_segment`` mixes that WAV into the segment's audio track with FFmpeg
(``amix``) and replaces the segment file. Pause/resume therefore keeps working
per segment and the microphone mute filter (``volume@mic``) is untouched.

Everything is defensive: if the package or the loopback device is missing, or
anything fails, ``start`` returns False / ``mix_into_segment`` keeps the
original file, and recording continues with the microphone only.
"""
import logging
import os
import subprocess
import sys
import threading
import time
import wave
from typing import Callable, List, Optional

_log = logging.getLogger('recorder')


def _load_backend():
    """Return the pyaudiowpatch module, or None when unavailable."""
    if sys.platform != 'win32':
        return None
    try:
        import pyaudiowpatch as pyaudio  # type: ignore
        return pyaudio
    except Exception as exc:  # ImportError or a broken PortAudio DLL
        _log.warning('pyaudiowpatch not available: %s', exc)
        return None


def loopback_available() -> bool:
    """True when this platform/build can capture the system audio itself."""
    return _load_backend() is not None


class SystemAudioCapture:
    """Records the default output device (loopback) into a WAV file."""

    def __init__(self, wav_path: str):
        self._wav_path = wav_path
        self._pa = None
        self._stream = None
        self._wav: Optional[wave.Wave_write] = None
        self._lock = threading.Lock()
        self._rate = 0
        self._channels = 0
        self._frames = 0
        self._t0 = 0.0
        self._error: Optional[str] = None

    @property
    def wav_path(self) -> str:
        return self._wav_path

    @property
    def error(self) -> Optional[str]:
        return self._error

    def start(self) -> bool:
        pyaudio = _load_backend()
        if pyaudio is None:
            self._error = 'pyaudiowpatch no disponible'
            return False
        try:
            self._pa = pyaudio.PyAudio()
            wasapi = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            device = self._pa.get_device_info_by_index(wasapi['defaultOutputDevice'])
            if not device.get('isLoopbackDevice'):
                found = None
                for lb in self._pa.get_loopback_device_info_generator():
                    if device['name'] in lb['name']:
                        found = lb
                        break
                if found is None:
                    raise RuntimeError(f"no loopback device for {device['name']!r}")
                device = found
            self._rate = int(device['defaultSampleRate'])
            self._channels = max(1, min(2, int(device['maxInputChannels'])))
            self._wav = wave.open(self._wav_path, 'wb')
            self._wav.setnchannels(self._channels)
            self._wav.setsampwidth(2)  # paInt16
            self._wav.setframerate(self._rate)
            self._t0 = time.monotonic()
            self._stream = self._pa.open(
                format=pyaudio.paInt16,
                channels=self._channels,
                rate=self._rate,
                input=True,
                input_device_index=device['index'],
                frames_per_buffer=1024,
                stream_callback=self._on_data,
            )
            self._stream.start_stream()
            _log.info('System audio loopback started: %r rate=%d ch=%d',
                      device['name'], self._rate, self._channels)
            return True
        except Exception as exc:
            self._error = str(exc)
            _log.exception('System audio loopback failed to start: %s', exc)
            self._cleanup()
            return False

    def _pad_to_now(self):
        """WASAPI loopback delivers nothing while the output is silent; pad
        with zeros so the WAV stays aligned with wall-clock time (and with
        the video)."""
        expected = int((time.monotonic() - self._t0) * self._rate)
        missing = expected - self._frames
        if missing > self._rate // 20 and self._wav is not None:  # > 50 ms
            self._wav.writeframes(b'\x00' * (missing * self._channels * 2))
            self._frames += missing

    def _on_data(self, in_data, frame_count, time_info, status):
        import pyaudiowpatch as pyaudio  # type: ignore
        try:
            with self._lock:
                if self._wav is not None:
                    chunk_frames = len(in_data) // (self._channels * 2)
                    elapsed = int((time.monotonic() - self._t0) * self._rate)
                    # Pad the gap that preceded this chunk (silence period).
                    missing = elapsed - chunk_frames - self._frames
                    if missing > self._rate // 20:
                        self._wav.writeframes(b'\x00' * (missing * self._channels * 2))
                        self._frames += missing
                    self._wav.writeframes(in_data)
                    self._frames += chunk_frames
        except Exception:
            pass
        return (None, pyaudio.paContinue)

    def stop(self):
        with self._lock:
            try:
                if self._stream is not None:
                    self._stream.stop_stream()
            except Exception:
                pass
        with self._lock:
            try:
                self._pad_to_now()
            except Exception:
                pass
        self._cleanup()

    def _cleanup(self):
        with self._lock:
            for closer in (
                lambda: self._stream and self._stream.close(),
                lambda: self._wav and self._wav.close(),
                lambda: self._pa and self._pa.terminate(),
            ):
                try:
                    closer()
                except Exception:
                    pass
            self._stream = self._wav = self._pa = None


def mix_into_segment(ffmpeg_exe: str, segment: str, wav_path: str,
                     has_mic: bool) -> bool:
    """Mix ``wav_path`` into ``segment`` in place. Returns True on success.

    On any failure the original segment is left untouched.
    """
    try:
        if not os.path.exists(wav_path) or os.path.getsize(wav_path) < 1024:
            return False
        out = segment + '.mix.mp4'
        wav_prep = '[1:a]aresample=48000,aformat=channel_layouts=stereo'
        if has_mic:
            graph = (f'{wav_prep}[s];[0:a]aresample=48000,'
                     'aformat=channel_layouts=stereo[m];'
                     '[m][s]amix=inputs=2:duration=first:normalize=0,'
                     'alimiter=limit=0.95[aout]')
        else:
            graph = f'{wav_prep}[aout]'
        cmd: List[str] = [
            ffmpeg_exe, '-y', '-i', segment, '-i', wav_path,
            '-filter_complex', graph,
            '-map', '0:v', '-map', '[aout]',
            '-c:v', 'copy', '-c:a', 'aac', '-b:a', '128k',
            '-shortest', out,
        ]
        extra = {'creationflags': subprocess.CREATE_NO_WINDOW} if sys.platform == 'win32' else {}
        r = subprocess.run(cmd, capture_output=True, timeout=600, **extra)
        if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) == 0:
            _log.error('System audio mix failed rc=%s: %s', r.returncode,
                       r.stderr.decode(errors='replace')[-600:])
            if os.path.exists(out):
                os.remove(out)
            return False
        os.replace(out, segment)
        _log.info('System audio mixed into %s', segment)
        return True
    except Exception as exc:
        _log.exception('System audio mix error: %s', exc)
        return False
