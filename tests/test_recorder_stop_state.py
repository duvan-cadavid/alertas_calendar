"""PQR 1829 — stop/pause state machine of ScreenRecorder with in-memory doubles.

Run:  QT_QPA_PLATFORM=offscreen python -m unittest tests.test_recorder_stop_state -v
No real FFmpeg, no screen, no production access.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
os.environ['HOME'] = tempfile.mkdtemp()   # keep recorder.log out of the real home
os.environ['USERPROFILE'] = os.environ['HOME']
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6.QtCore import QCoreApplication

_app = QCoreApplication.instance() or QCoreApplication([])

from core import recorder as rec  # noqa: E402


class FakeStdin:
    """Mimics FFmpeg's interactive stdin: 'q' quits, 'c' swallows a line up to '\\n'."""

    def __init__(self, proc):
        self._proc = proc
        self._buf = b''
        self.writes = []
        self.closed = False

    def write(self, data: bytes):
        self.writes.append(data)
        self._buf += data

    def flush(self):
        self._feed()

    def close(self):
        self.closed = True
        self._feed()

    def _feed(self):
        while self._buf:
            ch, self._buf = self._buf[:1], self._buf[1:]
            if ch == b'c':
                if b'\n' not in self._buf:
                    # real FFmpeg keeps reading until '\n': 'q' is swallowed
                    self._buf = b''
                    return
                _, self._buf = self._buf.split(b'\n', 1)
            elif ch == b'q':
                self._proc.finish(0)
                return


class FakeStderr:
    def __init__(self, proc):
        self._proc = proc

    def read(self, n):
        self._proc.exited.wait()
        return b''


class FakeProc:
    def __init__(self, cmd, **kw):
        self.output = cmd[-1]
        with open(self.output, 'wb') as f:
            f.write(b'x' * 10)
        self.exited = threading.Event()
        self.returncode = None
        self.stdin = FakeStdin(self)
        self.stderr = FakeStderr(self)

    def finish(self, rc):
        self.returncode = rc
        self.exited.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self.exited.wait(timeout):
            raise TimeoutError
        return self.returncode

    def kill(self):
        self.finish(-9)


def fake_run(cmd, **kw):
    with open(cmd[-1], 'wb') as f:
        f.write(b'final')
    return mock.Mock(returncode=0, stderr=b'')


class Base(unittest.TestCase):
    def setUp(self):
        self.procs = []
        self.popen_override = None

        def popen(cmd, **kw):
            p = (self.popen_override or FakeProc)(cmd, **kw)
            self.procs.append(p)
            return p

        self.patches = [
            mock.patch.object(rec.subprocess, 'Popen', popen),
            mock.patch.object(rec.subprocess, 'run', fake_run),
            mock.patch.object(rec, 'is_mic_muted', lambda *_: False),
            mock.patch.object(rec, '_get_ffmpeg_exe', lambda: 'ffmpeg'),
        ]
        for p in self.patches:
            p.start()
        self.out = os.path.join(tempfile.mkdtemp(), 'out.mp4')
        self.r = rec.ScreenRecorder()
        self.finished, self.errors = [], []
        self.r.finished.connect(self.finished.append)
        self.r.error.connect(self.errors.append)
        self.r.start(rec.ScreenInfo(0, 'x', 0, 0, 100, 100), self.out)
        if self.wait_spawn:
            self.spawned(1)

    wait_spawn = True

    def spawned(self, n):
        self.assertTrue(self.pump(until=lambda: len(self.procs) >= n, timeout=3))

    def tearDown(self):
        for p in self.procs:
            p.finish(0)
        self.pump(timeout=0.5)
        for p in self.patches:
            p.stop()

    def pump(self, timeout=5.0, until=None):
        end = time.time() + timeout
        while time.time() < end:
            _app.processEvents()
            if until and until():
                return True
            time.sleep(0.01)
        return False


class StopTests(Base):
    def test_plain_stop_finishes(self):
        self.r.stop()
        self.assertTrue(self.pump(until=lambda: self.finished or self.errors))
        self.assertEqual(self.finished, [self.out])
        self.assertEqual(self.r.state, 'idle')

    # H5: ⏹ before the segment thread created the FFmpeg process (e.g. right
    # after Iniciar/Reanudar): stop() saw _proc=None, sent no 'q', FFmpeg ran
    # forever while the UI showed 'stopping'.
    def test_double_stop_is_harmless(self):
        self.r.stop()
        self.r.stop()
        self.pump(until=lambda: self.finished)
        self.assertEqual(len(self.finished), 1)

    # H2: ⏹ handled after pause() returned but before the segment's `done`
    # (queued) was delivered.  Old code: _finish() with the last segment missing.
    def test_pause_then_stop_before_done_delivered(self):
        self.r.pause()                       # blocks until fake FFmpeg exits
        self.r._seg_thread.wait()            # thread gone, `done` still queued
        self.assertEqual(self.r.state, 'pausing')
        self.r.stop()
        self.pump(until=lambda: self.finished or self.errors, timeout=3)
        self.assertEqual(self.errors, [], 'last segment must not be lost')
        self.assertEqual(self.finished, [self.out])
        self.assertEqual(self.r.state, 'idle')

    def test_pause_resume_pause_stop_keeps_all_segments(self):
        self.r.pause()
        self.pump(until=lambda: self.r.state == 'paused')
        self.r.resume()
        self.spawned(2)
        self.r.pause()
        self.r._seg_thread.wait()
        self.r.stop()                        # again before `done` is delivered
        self.pump(until=lambda: self.finished or self.errors, timeout=3)
        self.assertEqual(self.errors, [])
        self.assertEqual(len(self.r._segments), 2)
        self.assertEqual(len(self.finished), 1)

    def test_stop_while_paused(self):
        self.r.pause()
        self.pump(until=lambda: self.r.state == 'paused')
        self.r.stop()
        self.pump(until=lambda: self.finished or self.errors)
        self.assertEqual(self.finished, [self.out])

    def test_stop_right_after_resume(self):
        self.r.pause()
        self.pump(until=lambda: self.r.state == 'paused')
        self.r.resume()
        self.r.stop()
        self.pump(until=lambda: self.finished or self.errors)
        self.assertEqual(self.finished, [self.out])

    # H3: FFmpeg dies by itself (rc!=0/255, not stopped): old code emitted
    # nothing, state stayed 'recording' forever.
    def test_unexpected_ffmpeg_death_does_not_stick(self):
        self.procs[0].finish(1)
        self.pump(until=lambda: self.errors)
        self.assertTrue(self.errors)
        self.assertEqual(self.r.state, 'idle')

    # H4: segment error while 'stopping' (e.g. empty output): old code left
    # the recorder in 'stopping' so a new recording could never start.
    def test_segment_error_in_stopping_returns_to_idle(self):
        open(self.procs[0].output, 'wb').close()      # empty file => not file_ok
        self.r.stop()
        self.pump(until=lambda: self.errors)
        self.assertTrue(self.errors)
        self.assertEqual(self.r.state, 'idle')

    def test_error_after_resume_keeps_previous_segment(self):
        self.r.pause()
        self.pump(until=lambda: self.r.state == 'paused')
        self.r.resume()
        self.spawned(2)
        open(self.procs[1].output, 'wb').close()
        self.procs[1].finish(1)
        self.pump(until=lambda: self.finished or self.errors)
        self.assertEqual(self.finished, [self.out])
        self.assertEqual(self.r.state, 'idle')


class EarlyStopTests(Base):
    wait_spawn = False

    # H5: ⏹ before the segment thread created the FFmpeg process (e.g. right
    # after Iniciar/Reanudar): stop() saw _proc=None, sent no 'q', FFmpeg ran
    # forever while the UI showed 'stopping'.
    def test_stop_before_ffmpeg_spawned(self):
        self.r.stop()
        self.assertTrue(self.pump(until=lambda: self.finished or self.errors, timeout=5))
        self.assertEqual(self.finished, [self.out])


class WatchMuteStdinTests(Base):
    """H1: _watch_mute 'c' commands vs the 'q' written by stop()."""

    def test_mute_toggle_then_stop_quits(self):
        state = {'muted': False}
        with mock.patch.object(rec, 'is_mic_muted', lambda *_: state['muted']):
            self.r.stop()                    # baseline thread already running
            self.pump(until=lambda: self.finished)
        # dedicated thread with a mic so the watcher runs
        proc_holder = []
        self.popen_override = lambda cmd, **kw: (proc_holder.append(FakeProc(cmd)) or proc_holder[-1])
        t = rec._SegmentThread(['ffmpeg', os.path.join(tempfile.mkdtemp(), 's.mp4')],
                               os.path.join(tempfile.mkdtemp(), 's.mp4'), mic='mic')
        t._output = t._cmd[-1]
        with mock.patch.object(rec, 'is_mic_muted', lambda *_: state['muted']):
            t.start()
            time.sleep(0.5)
            state['muted'] = True
            time.sleep(0.8)                  # watcher writes the 'c' line
            t.stop()
            self.assertTrue(t.wait(5000), "'q' was ignored after a mute command")
        writes = proc_holder[0].stdin.writes
        self.assertTrue(any(w.startswith(b'c') and w.endswith(b'\n') for w in writes))
        self.assertEqual(writes[-1], b'q')

    def test_command_line_is_atomic(self):
        # the 'c' command must be ONE write ending in '\n' (a partial line makes
        # real FFmpeg swallow the following 'q'; verified with FFmpeg 6.1.1).
        p = FakeProc(['x', os.path.join(tempfile.mkdtemp(), 'a.mp4')])
        p.stdin.write(b'cvolume@mic -1 volume 0')   # partial: no newline
        p.stdin.write(b'q')
        self.assertIsNone(p.poll(), 'doc: partial command swallows q')


if __name__ == '__main__':
    unittest.main()
