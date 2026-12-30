"""Tests for the mandatory update dialog and its tray trigger."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PyQt6.QtWidgets import QApplication  # noqa: E402

from ui import forced_update, tray  # noqa: E402

app = QApplication.instance() or QApplication([])
URL = 'https://example.invalid/setup.exe'


class DialogTest(unittest.TestCase):
    def test_cannot_be_dismissed(self):
        dialog = forced_update.ForcedUpdateDialog('9.9.9', URL)
        dialog.show()
        dialog.reject()
        dialog.close()
        self.assertTrue(dialog.isVisible())
        dialog.hide()

    def test_installer_failure_offers_retry(self):
        dialog = forced_update.ForcedUpdateDialog('9.9.9', URL)
        with mock.patch.object(forced_update, 'launch_installer', side_effect=OSError('denied')):
            dialog._on_download_done('x.exe')
        self.assertEqual(dialog._button.text(), 'Reintentar')
        self.assertTrue(dialog._button.isEnabled())


class TrayEnforceTest(unittest.TestCase):
    def _tray(self, busy):
        obj = tray.TrayApp.__new__(tray.TrayApp)
        obj._forced_update_dialog = None
        obj._pending_forced_version = ''
        obj._update_action = mock.Mock()
        obj._tray = mock.Mock()
        obj._recorder_window = mock.Mock()
        obj._recorder_window.is_busy.return_value = busy
        return obj

    def _notify(self, obj, url=URL, frozen=True):
        with mock.patch.object(tray.sys, 'platform', 'win32'), \
                mock.patch.object(tray.sys, 'frozen', frozen, create=True), \
                mock.patch.object(tray.QTimer, 'singleShot') as later, \
                mock.patch.object(forced_update, 'ForcedUpdateDialog') as dialog:
            obj._on_update_available('9.9.9', url)
        return dialog, later

    def test_installed_app_gets_the_dialog(self):
        dialog, _ = self._notify(self._tray(busy=False))
        dialog.assert_called_once_with('9.9.9', URL)

    def test_waits_while_a_meeting_is_being_processed(self):
        dialog, later = self._notify(self._tray(busy=True))
        dialog.assert_not_called()
        later.assert_called_once()

    def test_not_forced_without_installer_or_from_source(self):
        for kwargs in ({'url': 'https://example.invalid/releases'}, {'frozen': False}):
            dialog, _ = self._notify(self._tray(busy=False), **kwargs)
            dialog.assert_not_called()


if __name__ == '__main__':
    unittest.main()
