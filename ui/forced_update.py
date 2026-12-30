"""Blocking dialog that forces the installed Windows app to the latest release."""
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (QApplication, QDialog, QLabel, QProgressBar,
                             QPushButton, QVBoxLayout)

from core.downloader import InstallerDownloader, launch_installer
from core.version import __version__


class ForcedUpdateDialog(QDialog):
    """Cannot be dismissed: the only way forward is installing the update."""

    def __init__(self, version: str, url: str):
        super().__init__()
        self._url = url
        self._downloader: InstallerDownloader | None = None

        self.setWindowTitle('Actualización obligatoria')
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.setWindowFlags(
            Qt.WindowType.Dialog
            | Qt.WindowType.CustomizeWindowHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(12)

        self._message = QLabel(
            f'Hay una nueva versión de Goujana Agenda (v{version}).\n\n'
            f'Tienes la v{__version__}. Debes actualizar para seguir usando la aplicación.')
        self._message.setWordWrap(True)
        layout.addWidget(self._message)

        self._progress = QProgressBar()
        self._progress.hide()
        layout.addWidget(self._progress)

        self._button = QPushButton('Actualizar ahora')
        self._button.clicked.connect(self._start_download)
        layout.addWidget(self._button)

    def reject(self) -> None:
        """Ignore Escape and any other attempt to dismiss the dialog."""

    def closeEvent(self, event) -> None:
        event.ignore()

    def _start_download(self) -> None:
        if self._downloader and self._downloader.isRunning():
            return
        self._button.setEnabled(False)
        self._button.setText('Descargando…')
        self._progress.setValue(0)
        self._progress.show()
        self._downloader = InstallerDownloader(self._url)
        self._downloader.progress.connect(self._progress.setValue)
        self._downloader.done.connect(self._on_download_done)
        self._downloader.error.connect(self._show_error)
        self._downloader.start()

    def _on_download_done(self, path: str) -> None:
        try:
            launch_installer(path)
        except OSError as e:
            self._show_error(str(e))
            return
        self._button.setText('Abriendo el instalador…')
        QTimer.singleShot(2_000, QApplication.instance().quit)

    def _show_error(self, msg: str) -> None:
        self._progress.hide()
        self._message.setText(
            f'No se pudo actualizar: {msg[:200]}\n\n'
            'Revisa la conexión a internet e inténtalo de nuevo.')
        self._button.setText('Reintentar')
        self._button.setEnabled(True)
