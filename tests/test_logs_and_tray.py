"""Tests for the full-log bug report, the compact FFmpeg log and the tray
guard that prevents a second recorder window while recording (PQR 1829)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from core import recorder, bug_report  # noqa: E402


class CompactStderrTest(unittest.TestCase):
    def test_progress_lines_are_sampled_and_the_rest_kept(self):
        progress = '\r'.join(
            f'frame={i} fps=28 q=34.0 size=100KiB time=00:00:{i % 60:02d}.00 '
            f'bitrate=269kbits/s speed=0.0443x' for i in range(2000))
        text = 'ffmpeg version 9\nOutput #0, mp4\n' + progress + '\n[q] command received.\n'
        out = recorder.compact_ffmpeg_stderr(text)
        self.assertIn('Output #0, mp4', out)
        self.assertIn('[q] command received.', out)
        self.assertIn('speed=0.0443x', out)            # the speed trend survives
        self.assertIn('frame=1999', out)               # last progress line kept
        self.assertLess(len(out.splitlines()), 40)


class LogFilesTest(unittest.TestCase):
    def test_rotated_backups_come_oldest_first_then_current(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / 'recorder.log'
            for name in ('recorder.log', 'recorder.log.1', 'recorder.log.2'):
                (Path(d) / name).write_text('x')
            with mock.patch.object(recorder, 'LOG_PATH', base):
                self.assertEqual([p.name for p in recorder.log_files()],
                                 ['recorder.log.2', 'recorder.log.1', 'recorder.log'])

    def test_empty_or_missing_files_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / 'recorder.log'
            base.write_text('')
            with mock.patch.object(recorder, 'LOG_PATH', base):
                self.assertEqual(recorder.log_files(), [])


class BugReportAttachmentsTest(unittest.TestCase):
    def _run(self, fail_name=None):
        with tempfile.TemporaryDirectory() as d:
            files = []
            for name in ('recorder.log.1', 'recorder.log', 'crash.log'):
                p = Path(d) / name
                p.write_text('data')
                files.append(p)
            client = mock.Mock()
            client.create_pqr.return_value = 77

            def add_comment(pqr_id, text, attach_path=None):
                if fail_name and attach_path and attach_path.endswith(fail_name):
                    raise RuntimeError('boom')
            client.add_comment.side_effect = add_comment
            done, error = [], []
            with mock.patch.object(bug_report, 'PQRClient', return_value=client), \
                    mock.patch.object(bug_report, 'attachment_paths', return_value=files):
                t = bug_report.BugReportThread('http://x', 't', '123', 'hola')
                t.done.connect(done.append)
                t.error.connect(error.append)
                t.run()
            return client, done, error

    def test_every_log_is_attached_in_its_own_comment(self):
        client, done, error = self._run()
        self.assertEqual(done, [77]); self.assertEqual(error, [])
        attached = [c.kwargs['attach_path'] for c in client.add_comment.call_args_list]
        self.assertEqual([os.path.basename(a) for a in attached],
                         ['recorder.log.1', 'recorder.log', 'crash.log'])

    def test_one_failed_attachment_does_not_sink_the_report(self):
        client, done, error = self._run(fail_name='recorder.log')
        self.assertEqual(done, [77]); self.assertEqual(error, [])
        texts = [c.args[1] for c in client.add_comment.call_args_list]
        self.assertTrue(any('No se pudieron adjuntar' in t for t in texts))


class TrayShowRecorderTest(unittest.TestCase):
    def _tray(self, window):
        from ui import tray
        obj = tray.TrayApp.__new__(tray.TrayApp)
        obj._recorder_window = window
        obj.config = mock.Mock()
        return tray, obj

    def test_hidden_window_that_is_recording_is_not_replaced(self):
        window = mock.Mock()
        window.isVisible.return_value = False
        window.is_recording.return_value = True
        tray, obj = self._tray(window)
        with mock.patch('ui.recorder_window.RecorderWindow') as new_window:
            obj.show_recorder()
        new_window.assert_not_called()
        window.focus_recording.assert_called_once()
        self.assertIs(obj._recorder_window, window)

    def test_deleted_qt_object_is_replaced(self):
        window = mock.Mock()
        window.isVisible.side_effect = RuntimeError('deleted')
        tray, obj = self._tray(window)
        with mock.patch('ui.recorder_window.RecorderWindow') as new_window:
            obj.show_recorder()
        new_window.assert_called_once()


if __name__ == '__main__':
    unittest.main()
