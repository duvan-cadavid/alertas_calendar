import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt, QRect, QTimer, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QComboBox, QCheckBox, QFrame, QSizePolicy, QScrollArea, QSlider,
    QApplication, QLineEdit, QListWidget, QListWidgetItem,
)

from core.mic_volume import get_mic_volume, set_mic_volume

from config.settings import Config
from core.recorder import ScreenRecorder, ScreenInfo, get_screens, get_audio_devices, resolve_mic_id, ffmpeg_available, LOG_PATH
from core.transcriber import TranscriberThread
from core.summarizer import SummarizerThread
from core.pqr_client import (
    PQRClient, build_pqr_description, summary_to_html, transcript_to_html,
    PRIORITY_ALTA, STATE_EN_PROCESO,
)
from core.task_extractor import TaskExtractorThread
from core.task_scheduler import TaskSchedulerThread
from api.client import GoujanaClient, Customer, Appointment

_log = logging.getLogger('recorder')   # same file as core/recorder.py (recorder.log)


class ScreenThumbnailSelector(QWidget):
    """Clickable screenshot cards for selecting which screen to record.

    Shows a live screenshot of every connected monitor side by side.
    The user clicks the image that matches the screen they want to capture.
    Works at any resolution or DPI; uses a horizontal scroll for 3+ screens.
    """

    _TW = 240   # thumbnail width  (logical px)
    _TH = 135   # thumbnail height (16 : 9)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._screens:  List[ScreenInfo] = []
        self._cards:    list = []     # list of (QLabel thumb, bool has_pixmap)
        self._selected  = 0

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setStyleSheet(
            'QScrollArea { border:none; background:transparent; }'
            'QScrollBar:horizontal { background:#181825; height:6px; border-radius:3px; }'
            'QScrollBar::handle:horizontal { background:#45475a; border-radius:3px; min-width:20px; }'
            'QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }'
        )
        self._scroll.setFixedHeight(self._TH + 42)   # thumb + label + spacing

        self._inner = QWidget()
        self._row   = QHBoxLayout(self._inner)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(12)
        self._row.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)

        self._scroll.setWidget(self._inner)
        outer.addWidget(self._scroll)

    # ── Public ────────────────────────────────────────────────────

    def load(self, screens: List[ScreenInfo], selected_name: str = '') -> None:
        """(Re)populate cards with fresh screenshots and restore selection."""
        self._screens = screens
        self._cards.clear()

        while self._row.count():
            item = self._row.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        qt_screens = QApplication.screens()
        for idx, info in enumerate(screens):
            self._row.addWidget(self._make_card(idx, info, qt_screens))

        sel = next((i for i, s in enumerate(screens) if s.name == selected_name), 0)
        self._apply(sel)

    def selected_screen(self) -> Optional[ScreenInfo]:
        if self._selected < len(self._screens):
            return self._screens[self._selected]
        return self._screens[0] if self._screens else None

    def selected_label(self) -> str:
        s = self.selected_screen()
        return f'Pantalla {self._selected + 1}  ({s.width}×{s.height})' if s else '—'

    # ── Internal ──────────────────────────────────────────────────

    def _make_card(self, idx: int, info: ScreenInfo, qt_screens: list) -> QWidget:
        card = QWidget()
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        vbox = QVBoxLayout(card)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(5)

        thumb = QLabel()
        thumb.setFixedSize(self._TW, self._TH)
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)

        has_px = False
        if idx < len(qt_screens):
            px = qt_screens[idx].grabWindow(0)
            if not px.isNull():
                thumb.setPixmap(
                    px.scaled(self._TW - 4, self._TH - 4,
                              Qt.AspectRatioMode.KeepAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
                )
                has_px = True

        if not has_px:
            thumb.setText(f'🖥\nPantalla {idx + 1}')

        self._cards.append((thumb, has_px))
        vbox.addWidget(thumb)

        lbl = QLabel(f'Pantalla {idx + 1}  ·  {info.width}×{info.height}')
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet('font-size:11px; color:#6c7086; background:transparent; border:none;')
        vbox.addWidget(lbl)

        for w in (card, thumb, lbl):
            w.mousePressEvent = lambda _e, i=idx: self._apply(i)

        return card

    def _apply(self, idx: int) -> None:
        self._selected = idx
        for i, (thumb, has_px) in enumerate(self._cards):
            border = '3px solid #89b4fa' if i == idx else '2px solid #313244'
            base   = f'border:{border}; border-radius:6px; background:#1e1e2e;'
            thumb.setStyleSheet(base if has_px else base + ' color:#6c7086; font-size:13px;')


_STYLE = """
QWidget {
    background-color: #11111b;
    color: #cdd6f4;
    font-family: 'Segoe UI', 'Ubuntu', Arial, sans-serif;
    font-size: 13px;
}
QComboBox {
    background-color: #1e1e2e; color: #cdd6f4;
    border: 1px solid #313244; border-radius: 6px; padding: 6px 10px;
}
QComboBox::drop-down { border: none; }
QComboBox QAbstractItemView {
    background-color: #1e1e2e; color: #cdd6f4;
    selection-background-color: #313244;
}
QCheckBox { color: #cdd6f4; spacing: 8px; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 4px;
    border: 1px solid #45475a; background: #1e1e2e;
}
QCheckBox::indicator:checked { background: #89b4fa; border-color: #89b4fa; }
QPushButton#btn_start {
    background-color: #1e3a5f; color: #89b4fa;
    border: 2px solid #89b4fa; border-radius: 12px;
    font-size: 22px; font-weight: bold;
    min-height: 80px; min-width: 280px;
}
QPushButton#btn_start:hover  { background-color: #264a73; }
QPushButton#btn_start:disabled { background-color: #181825; color: #45475a; border-color: #313244; }
QPushButton#btn_config {
    background-color: #1e1e2e; color: #89b4fa;
    border: 1px solid #313244; border-radius: 6px;
    padding: 6px 14px; font-size: 12px;
}
QPushButton#btn_config:hover { background-color: #313244; }
QPushButton#btn_save_config {
    background-color: #1e3a5f; color: #89b4fa;
    border: 1px solid #89b4fa; border-radius: 8px;
    padding: 8px 20px; font-weight: bold;
}
QPushButton#btn_save_config:hover { background-color: #264a73; }
QLabel#config_val {
    color: #a6adc8; font-size: 12px;
}
QLabel#config_val:hover { color: #cdd6f4; }
QFrame#sep { background-color: #313244; }
QScrollArea { border: none; background: transparent; }
QSlider#vol_slider::groove:horizontal {
    height: 6px; background: #313244; border-radius: 3px;
}
QSlider#vol_slider::handle:horizontal {
    background: #89b4fa; border: none;
    width: 14px; height: 14px; border-radius: 7px; margin: -4px 0;
}
QSlider#vol_slider::sub-page:horizontal {
    background: #89b4fa; border-radius: 3px;
}
QSlider#vol_slider:disabled::sub-page:horizontal { background: #45475a; }
QSlider#vol_slider:disabled::handle:horizontal   { background: #45475a; }
QScrollBar:vertical { background: #181825; width: 8px; border-radius: 4px; }
QScrollBar::handle:vertical { background: #45475a; border-radius: 4px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""


def _sep():
    f = QFrame()
    f.setObjectName('sep')
    f.setFrameShape(QFrame.Shape.HLine)
    f.setFixedHeight(1)
    return f


class _CustomerSearchThread(QThread):
    done = pyqtSignal(list)
    fail = pyqtSignal(str)

    def __init__(self, client: GoujanaClient, term: str, parent=None):
        super().__init__(parent)
        self._client = client
        self._term = term

    def run(self):
        try:
            self.done.emit(self._client.search_customers(self._term))
        except Exception as e:
            self.fail.emit(str(e))


class _TodayAppointmentsThread(QThread):
    done = pyqtSignal(list)
    fail = pyqtSignal(str)

    def __init__(self, client: GoujanaClient, user_id: str, parent=None):
        super().__init__(parent)
        self._client = client
        self._user_id = user_id

    def run(self):
        try:
            self.done.emit(self._client.get_today_appointments(self._user_id))
        except Exception as e:
            self.fail.emit(str(e))


class _PQRCreationThread(QThread):
    """Crea el PQR + comentario con la grabación adjunta (ver core/pqr_client.py)."""
    done = pyqtSignal(int)
    fail = pyqtSignal(str)

    def __init__(self, pqr_client: PQRClient, customer_id: int, title: str,
                 description_html: str, comment_text: str, attach_path: str,
                 causing_by: int = None, state: str = None, priority: str = None,
                 existing_pqr_id: int = None, parent=None):
        super().__init__(parent)
        self._pqr = pqr_client
        self._state = state
        self._priority = priority
        # Set as soon as the PQR exists, so a failure uploading the recording
        # does not lose the id (a retry then only re-sends the comment instead
        # of creating a duplicate PQR).
        self.created_pqr_id = existing_pqr_id
        self._customer_id = customer_id
        self._title = title
        self._description = description_html
        self._comment_text = comment_text
        self._attach_path = attach_path
        self._causing_by = causing_by

    def run(self):
        try:
            if self.created_pqr_id is None:
                extra = {}
                if self._state:
                    extra['state'] = self._state
                if self._priority:
                    extra['priority'] = self._priority
                _log.info('PQR: creating (customer=%s, title=%r)', self._customer_id, self._title)
                self.created_pqr_id = self._pqr.create_pqr(
                    self._customer_id, self._title, self._description,
                    causing_by=self._causing_by, **extra)
                _log.info('PQR: created #%s', self.created_pqr_id)
            _log.info('PQR: attaching recording %s to #%s', self._attach_path, self.created_pqr_id)
            self._pqr.add_comment(self.created_pqr_id, self._comment_text,
                                  attach_path=self._attach_path)
            _log.info('PQR: #%s complete', self.created_pqr_id)
            self.done.emit(self.created_pqr_id)
        except Exception as e:
            _log.error('PQR: failed (%s): %s', type(e).__name__, e, exc_info=True)
            self.fail.emit(f'{type(e).__name__}: {e}')


class RecorderWindow(QWidget):

    def __init__(self, config: Config, parent=None):
        super().__init__(parent)
        self._config = config
        self.setWindowTitle('Grabación de Pantalla')
        self.setMinimumSize(600, 500)
        self.setStyleSheet(_STYLE)

        self._recorder   = ScreenRecorder(self)
        self._transcriber: Optional[TranscriberThread] = None
        self._summarizer:  Optional[SummarizerThread]  = None
        self._indicator      = None          # RecordingIndicator (shown while recording)
        self._border         = None          # RecordingBorderOverlay (pulsing screen border)
        self._rec_screen_geo = QRect()       # geometry of the screen being recorded
        self._results_win    = None          # RecordingResultsWindow

        self._screens:   List[ScreenInfo] = []
        self._mics:      list = []
        self._sys_devs:  list = []
        self._current_output = ''
        self._trans_text = ''
        self._sum_text   = ''
        self._trans_done = False
        self._sum_done   = False

        # ── Cliente (obligatorio: quien recibe el PQR de esta grabación) ──
        # Se pide DESPUÉS de grabar, no antes: no debe interponerse entre el
        # profesional y el botón de grabar. Si el resumen ya está listo y
        # todavía no hay cliente, _create_pqr() se queda "pendiente" y
        # _on_customer_picked()/_on_appt_combo_changed() lo disparan solos en
        # cuanto se elige uno.
        self._selected_customer: Optional[Customer] = None
        self._customer_search_thread: Optional[_CustomerSearchThread] = None
        self._appts_thread: Optional[_TodayAppointmentsThread] = None
        self._today_appts: List[Appointment] = []
        self._pqr_thread: Optional[_PQRCreationThread] = None
        self._pqr_pending = False   # resumen listo, esperando que se elija cliente
        self._pqr_id: Optional[int] = None
        self._pqr_partial_id: Optional[int] = None   # PQR creado pero sin la grabación adjunta
        self._meeting_finished = False   # la reunión anterior ya terminó → su estado no debe filtrarse a la siguiente

        # ── Tareas resultantes (propuestas por IA, el asesor confirma) ──
        self._task_extractor_thread: Optional[TaskExtractorThread] = None
        self._task_scheduler_thread: Optional[TaskSchedulerThread] = None

        self._recorder.recording_started.connect(self._on_rec_started)
        self._recorder.paused.connect(self._on_rec_paused)
        self._recorder.resumed.connect(self._on_rec_resumed)
        self._recorder.finished.connect(self._on_rec_finished)
        self._recorder.error.connect(self._on_rec_error)
        self._recorder.notice.connect(lambda m: self._set_status(f'⚠ {m}', '#f9e2af'))

        self._build_ui()
        self._load_devices()
        self._refresh_config_summary()
        self._check_ffmpeg()
        self._load_today_appointments()

    # ── Build UI ──────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(40, 32, 40, 32)
        layout.setSpacing(20)

        # ── Title ─────────────────────────────────────────────────
        title = QLabel('🎬  Grabación de Pantalla')
        title.setStyleSheet('font-size: 22px; font-weight: bold; color: #89b4fa;')
        layout.addWidget(title)
        layout.addWidget(_sep())

        # ── Config summary ────────────────────────────────────────
        cfg_hdr = QHBoxLayout()
        cfg_hdr.addWidget(self._lbl('CONFIGURACIÓN DE DISPOSITIVOS', '11px', '#6c7086'))
        cfg_hdr.addStretch()
        self._btn_change = QPushButton('✏  Cambiar')
        self._btn_change.setObjectName('btn_config')
        self._btn_change.clicked.connect(self._toggle_config_panel)
        cfg_hdr.addWidget(self._btn_change)
        layout.addLayout(cfg_hdr)

        # Summary labels (shown when config is saved)
        self._lbl_screen = self._config_val('🖥  —')
        self._lbl_mic    = self._config_val('🎙  —')
        self._lbl_sys    = self._config_val('🔊  —')
        self._lbl_folder = self._config_val('📁  —')
        self._summary_box = QWidget()
        sb = QVBoxLayout(self._summary_box)
        sb.setContentsMargins(12, 8, 12, 8)
        sb.setSpacing(4)
        self._summary_box.setStyleSheet(
            'QWidget { background:#1e1e2e; border-radius:8px; border:1px solid #313244; }')
        for lbl in (self._lbl_screen, self._lbl_mic, self._lbl_sys, self._lbl_folder):
            sb.addWidget(lbl)
        layout.addWidget(self._summary_box)

        # Config panel (hidden by default when config exists)
        self._config_panel = self._build_config_panel()
        layout.addWidget(self._config_panel)

        layout.addWidget(_sep())

        # ── Mic volume (always visible) ───────────────────────────
        layout.addWidget(self._build_volume_row())
        layout.addWidget(_sep())

        # ── Cliente (obligatorio) ───────────────────────────────────
        layout.addWidget(self._build_customer_panel())
        layout.addWidget(_sep())

        # ── Status label ──────────────────────────────────────────
        self._status_lbl = QLabel('')
        self._status_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_lbl.setWordWrap(True)
        self._status_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse |
            Qt.TextInteractionFlag.TextSelectableByKeyboard)
        layout.addWidget(self._status_lbl)

        # ── Start button ──────────────────────────────────────────
        btn_box = QHBoxLayout()
        btn_box.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._btn_start = QPushButton('▶  Iniciar grabación')
        self._btn_start.setObjectName('btn_start')
        self._btn_start.clicked.connect(self._on_start_clicked)
        btn_box.addWidget(self._btn_start)
        layout.addLayout(btn_box)

        # ── Diagnostics link ──────────────────────────────────────
        diag_row = QHBoxLayout()
        diag_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._btn_log = QPushButton('📋  Ver log de diagnóstico')
        self._btn_log.setObjectName('btn_config')
        self._btn_log.clicked.connect(self._open_log)
        diag_row.addWidget(self._btn_log)
        layout.addLayout(diag_row)

        layout.addStretch()
        scroll.setWidget(container)
        root.addWidget(scroll)

    def _build_config_panel(self) -> QWidget:
        panel = QWidget()
        panel.setStyleSheet(
            'QWidget { background:#1e1e2e; border-radius:10px; border:1px solid #313244; }')
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        hdr_row = QHBoxLayout()
        hdr_row.addWidget(self._lbl('PANTALLA  —  haz clic en la imagen que ves', '11px', '#6c7086'))
        hdr_row.addStretch()
        btn_refresh = QPushButton('↻')
        btn_refresh.setObjectName('btn_config')
        btn_refresh.setFixedSize(26, 26)
        btn_refresh.setToolTip('Tomar nuevas capturas de pantalla')
        btn_refresh.clicked.connect(self._refresh_screenshots)
        hdr_row.addWidget(btn_refresh)
        layout.addLayout(hdr_row)

        self._screen_selector = ScreenThumbnailSelector()
        layout.addWidget(self._screen_selector)

        layout.addWidget(self._lbl('MICRÓFONO', '11px', '#6c7086'))
        mic_row = QHBoxLayout()
        self._chk_mic = QCheckBox('Activar micrófono')
        self._chk_mic.setChecked(True)
        self._chk_mic.setEnabled(False)   # microphone is mandatory
        self._chk_mic.stateChanged.connect(self._on_mic_chk_changed)
        mic_row.addWidget(self._chk_mic)
        layout.addLayout(mic_row)
        self._mic_combo = QComboBox()
        self._mic_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._mic_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(self._mic_combo)

        layout.addWidget(self._lbl('AUDIO DEL SISTEMA', '11px', '#6c7086'))
        sys_row = QHBoxLayout()
        self._chk_sys = QCheckBox('Activar audio del sistema')
        self._chk_sys.setChecked(True)
        self._chk_sys.stateChanged.connect(
            lambda: self._sys_combo.setEnabled(self._chk_sys.isChecked()))
        sys_row.addWidget(self._chk_sys)
        layout.addLayout(sys_row)
        self._sys_combo = QComboBox()
        self._sys_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._sys_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout.addWidget(self._sys_combo)

        save_row = QHBoxLayout()
        save_row.addStretch()
        btn_save = QPushButton('✓  Guardar configuración')
        btn_save.setObjectName('btn_save_config')
        btn_save.clicked.connect(self._save_device_config)
        save_row.addWidget(btn_save)
        layout.addLayout(save_row)

        return panel

    def _build_customer_panel(self) -> QWidget:
        """Panel para atar la grabación a un cliente del ERP.

        El PQR que se crea al terminar la transcripción necesita un
        ``customer`` id (base_model_s.User) — ver core/pqr_client.py. Vincular
        una cita de hoy es solo un atajo opcional para rellenar la búsqueda
        más rápido. Elegir un cliente es obligatorio para que el PQR se cree,
        pero se pide DESPUÉS de grabar (cuando el resumen ya está listo), no
        antes — no bloquea el inicio de la grabación, ver _create_pqr().
        """
        panel = QWidget()
        panel.setStyleSheet(
            'QWidget { background:#1e1e2e; border-radius:10px; border:1px solid #313244; }')
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        layout.addWidget(self._lbl(
            'CLIENTE  —  se usa para el PQR de la reunión (se pide al terminar de grabar)',
            '11px', '#6c7086'))

        # Atajo opcional: cita de hoy
        appt_row = QHBoxLayout()
        appt_row.addWidget(self._lbl('Vincular a cita de hoy (opcional):', '12px'))
        self._appt_combo = QComboBox()
        self._appt_combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._appt_combo.addItem('Cargando citas de hoy…', None)
        self._appt_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._appt_combo.currentIndexChanged.connect(self._on_appt_combo_changed)
        appt_row.addWidget(self._appt_combo)
        layout.addLayout(appt_row)

        # Búsqueda manual
        search_row = QHBoxLayout()
        self._customer_search_edit = QLineEdit()
        self._customer_search_edit.setPlaceholderText('Identificación, celular o correo del cliente')
        self._customer_search_edit.returnPressed.connect(self._on_customer_search_clicked)
        search_row.addWidget(self._customer_search_edit)
        btn_search = QPushButton('🔎  Buscar')
        btn_search.setObjectName('btn_config')
        btn_search.clicked.connect(self._on_customer_search_clicked)
        search_row.addWidget(btn_search)
        layout.addLayout(search_row)

        self._customer_results = QListWidget()
        self._customer_results.setFixedHeight(90)
        self._customer_results.setStyleSheet(
            'QListWidget { background:#181825; border:1px solid #313244; border-radius:6px; }'
            'QListWidget::item { padding:4px 8px; }'
            'QListWidget::item:selected { background:#313244; color:#89b4fa; }')
        self._customer_results.itemClicked.connect(self._on_customer_picked)
        layout.addWidget(self._customer_results)

        self._customer_selected_lbl = QLabel('⚠  Ningún cliente seleccionado')
        self._customer_selected_lbl.setStyleSheet('color:#fb923c; font-size:12px; font-weight:bold;')
        self._customer_selected_lbl.setWordWrap(True)
        layout.addWidget(self._customer_selected_lbl)

        return panel

    def _appointments_client(self) -> GoujanaClient:
        return GoujanaClient(self._config.server_url, self._config.api_token, self._config.timezone)

    def _load_today_appointments(self):
        if self._appts_thread and self._appts_thread.isRunning():
            return
        self._appts_thread = _TodayAppointmentsThread(
            self._appointments_client(), self._config.user_id, self)
        self._appts_thread.done.connect(self._on_today_appts_done)
        self._appts_thread.fail.connect(self._on_today_appts_fail)
        self._appts_thread.start()

    def _on_today_appts_done(self, appointments: List[Appointment]):
        self._today_appts = appointments
        self._appt_combo.blockSignals(True)
        self._appt_combo.clear()
        self._appt_combo.addItem('— Elegir cita de hoy —', None)
        for appt in appointments:
            label = f'{appt.start_date.strftime("%I:%M %p").lstrip("0")}  {appt.customer_name or appt.text}'
            self._appt_combo.addItem(label, appt.id)
        self._appt_combo.blockSignals(False)

    def _on_today_appts_fail(self, msg: str):
        self._appt_combo.clear()
        self._appt_combo.addItem('No se pudieron cargar las citas de hoy', None)

    def _on_appt_combo_changed(self, index: int):
        appt_id = self._appt_combo.itemData(index)
        if not appt_id:
            return
        appt = next((a for a in self._today_appts if a.id == appt_id), None)
        if not appt:
            return
        if appt.customer_id:
            self._selected_customer = Customer(id=appt.customer_id, full_name=appt.customer_name)
            self._customer_selected_lbl.setText(f'✓  Cliente (de la cita): {appt.customer_name}')
            self._customer_selected_lbl.setStyleSheet('color:#4ade80; font-size:12px; font-weight:bold;')
            self._retry_pending_pqr()
        else:
            # La cita no trae un customer_id resoluble — deja que la busque a mano.
            self._customer_search_edit.setText(appt.customer_name)
            self._on_customer_search_clicked()

    def _on_customer_search_clicked(self):
        term = self._customer_search_edit.text().strip()
        if not term:
            return
        if self._customer_search_thread and self._customer_search_thread.isRunning():
            return
        self._customer_results.clear()
        self._customer_results.addItem('Buscando…')
        self._customer_search_thread = _CustomerSearchThread(
            self._appointments_client(), term, self)
        self._customer_search_thread.done.connect(self._on_customer_search_done)
        self._customer_search_thread.fail.connect(self._on_customer_search_fail)
        self._customer_search_thread.start()

    def _on_customer_search_done(self, customers: List[Customer]):
        self._customer_results.clear()
        if not customers:
            self._customer_results.addItem('Sin resultados. Verifica el dato o intenta otro campo.')
            return
        for c in customers:
            item = QListWidgetItem(c.display_label())
            item.setData(Qt.ItemDataRole.UserRole, c)
            self._customer_results.addItem(item)

    def _on_customer_search_fail(self, msg: str):
        self._customer_results.clear()
        self._customer_results.addItem(f'Error al buscar: {msg[:80]}')

    def _on_customer_picked(self, item: QListWidgetItem):
        customer = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(customer, Customer):
            return
        self._selected_customer = customer
        self._customer_selected_lbl.setText(f'✓  Cliente seleccionado: {customer.display_label()}')
        self._customer_selected_lbl.setStyleSheet('color:#4ade80; font-size:12px; font-weight:bold;')
        self._retry_pending_pqr()

    def _retry_pending_pqr(self):
        """El resumen ya estaba listo cuando se pidió el cliente — ahora que
        hay uno, dispara la creación del PQR que quedó en espera."""
        if self._pqr_pending:
            self._pqr_pending = False
            self._create_pqr()

    # ── Helpers ───────────────────────────────────────────────────

    @staticmethod
    def _lbl(text: str, size: str = '13px', color: str = '#cdd6f4') -> QLabel:
        l = QLabel(text)
        l.setStyleSheet(f'font-size: {size}; color: {color}; letter-spacing: 1px;')
        return l

    @staticmethod
    def _config_val(text: str) -> QLabel:
        l = QLabel(text)
        l.setObjectName('config_val')
        l.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse |
            Qt.TextInteractionFlag.TextSelectableByKeyboard)
        return l

    def _set_status(self, text: str, color: str = '#6c7086'):
        self._status_lbl.setStyleSheet(f'font-size: 12px; color: {color};')
        self._status_lbl.setText(text)

    # ── Device loading ────────────────────────────────────────────

    def _load_devices(self):
        self._screens = get_screens()
        self._screen_selector.load(self._screens, self._config.rec_screen_name)

        self._mics, self._sys_devs = get_audio_devices()
        self._mic_combo.clear()
        self._sys_combo.clear()

        if self._mics:
            for device_id, display in self._mics:
                self._mic_combo.addItem(display, device_id)
        else:
            self._mic_combo.setEnabled(False)
            self._mic_combo.addItem('No se detectaron micrófonos')

        if self._sys_devs:
            for device_id, display in self._sys_devs:
                self._sys_combo.addItem(display, device_id)
        else:
            self._chk_sys.setEnabled(False)
            self._sys_combo.setEnabled(False)
            self._sys_combo.addItem('No se detectó audio del sistema')

        mic_id = resolve_mic_id(self._config.rec_mic_id, self._mics)
        for combo, saved_id in [(self._mic_combo, mic_id),
                                 (self._sys_combo, self._config.rec_sys_id)]:
            for i in range(combo.count()):
                if combo.itemData(i) == saved_id:
                    combo.setCurrentIndex(i)
                    break

    def _check_ffmpeg(self):
        if not ffmpeg_available():
            self._btn_start.setEnabled(False)
            self._btn_start.setText('FFmpeg no encontrado')
            self._set_status(
                '⚠  Instala FFmpeg y agrégalo al PATH del sistema', '#f38ba8')

    def _is_configured(self) -> bool:
        return bool(self._config.rec_screen_name)

    def _refresh_config_summary(self):
        if self._is_configured():
            self._config_panel.hide()
            self._summary_box.show()
            self._lbl_screen.setText(f'🖥  {self._screen_selector.selected_label()}')
            mic_label = self._mic_display(self._config.rec_mic_id) or 'Desactivado'
            sys_label = self._sys_display(self._config.rec_sys_id) or 'Desactivado'
            self._lbl_mic.setText(f'🎙  Micrófono: {mic_label}')
            self._lbl_sys.setText(f'🔊  Sistema: {sys_label}')
            self._lbl_folder.setText(f'📁  {self._config.recordings_folder}')
        else:
            self._summary_box.hide()
            self._config_panel.show()
            self._btn_change.hide()

    def _mic_display(self, device_id: str) -> str:
        if not device_id:
            return ''
        for did, label in self._mics:
            if did == device_id:
                return label.replace('🎙 ', '')
        return device_id

    def _sys_display(self, device_id: str) -> str:
        if not device_id:
            return ''
        for did, label in self._sys_devs:
            if did == device_id:
                return label.replace('🔊 ', '')
        return device_id

    def _toggle_config_panel(self):
        if self._config_panel.isVisible():
            self._config_panel.hide()
            self._summary_box.show()
        else:
            self._summary_box.hide()
            self._config_panel.show()
            self._refresh_screenshots()

    def _refresh_screenshots(self):
        """Vuelve a preguntarle al sistema qué pantallas hay, no solo retoma
        capturas de las que ya conocía (era el bug: si conectas un monitor
        después de abrir esta ventana, el botón "↻" seguía mostrando solo
        las pantallas de cuando arrancó la app — self._screens nunca se
        refrescaba). Se llama aquí y al abrir el panel de configuración
        (_toggle_config_panel); a propósito NO se llama desde
        _on_start_clicked() — ver el comentario ahí sobre por qué repetir
        esto en la ruta de "empezar a grabar" causó cierres de la app en
        Windows."""
        sel = self._screen_selector.selected_screen()
        selected_name = sel.name if sel else self._config.rec_screen_name
        self._screens = get_screens()
        self._screen_selector.load(self._screens, selected_name)

    def _build_volume_row(self) -> QWidget:
        """Always-visible mic OS volume control."""
        row = QWidget()
        row.setStyleSheet(
            'QWidget { background:#1e1e2e; border-radius:8px; border:1px solid #313244; }')
        layout = QHBoxLayout(row)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(10)

        lbl = QLabel('🎙  Volumen del micrófono (sistema):')
        lbl.setStyleSheet('font-size: 12px; color: #a6adc8; border: none;')
        layout.addWidget(lbl)

        self._vol_slider = QSlider(Qt.Orientation.Horizontal)
        self._vol_slider.setObjectName('vol_slider')
        self._vol_slider.setRange(0, 100)
        self._vol_slider.setValue(int(get_mic_volume() * 100))
        self._vol_slider.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout.addWidget(self._vol_slider)

        self._vol_pct = QLabel(f'{self._vol_slider.value()}%')
        self._vol_pct.setFixedWidth(36)
        self._vol_pct.setStyleSheet('font-size: 12px; color: #89b4fa; border: none;')
        layout.addWidget(self._vol_pct)

        self._vol_slider.valueChanged.connect(self._on_vol_changed)
        return row

    def _on_mic_chk_changed(self):
        self._mic_combo.setEnabled(bool(self._mics))

    def _on_vol_changed(self, value: int):
        self._vol_pct.setText(f'{value}%')
        set_mic_volume(value / 100.0)

    def _save_device_config(self):
        screen = self._screen_selector.selected_screen()
        if screen:
            self._config.rec_screen_name = screen.name
        self._config.rec_mic_id = (
            self._mic_combo.currentData() if self._mics else ''
        )
        self._config.rec_sys_id = (
            self._sys_combo.currentData()
            if self._chk_sys.isChecked() and self._sys_devs else ''
        )
        self._config.save()
        self._btn_change.show()
        self._refresh_config_summary()

    # ── Recording controls ────────────────────────────────────────

    def _resolve_screen(self) -> Optional[ScreenInfo]:
        """Find the saved screen by name in the current screen list."""
        name = self._config.rec_screen_name
        for s in self._screens:
            if s.name == name:
                return s
        return self._screens[0] if self._screens else None

    def _build_output_path(self) -> str:
        folder = self._config.recordings_folder or str(Path.home() / 'Videos' / 'goujana')
        os.makedirs(folder, exist_ok=True)
        ts = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        return os.path.join(folder, f'grabacion_{ts}.mp4')

    def _on_start_clicked(self):
        if not self._is_configured():
            self._set_status('⚠  Guarda la configuración de dispositivos primero.', '#fb923c')
            return

        # NOTA: antes esto también volvía a llamar get_screens()/recargaba
        # las miniaturas aquí mismo, para cubrir el caso de que el layout de
        # monitores cambiara mientras la ventana estaba abierta sin usar el
        # botón "↻". Se revirtió: en Windows esa función pasa por un
        # callback nativo de ctypes (EnumDisplayMonitors, ver
        # core/recorder.py _win32_monitor_positions) y 2 clientes reportaron
        # que la app se cerraba entera al dar clic en "Iniciar grabación" —
        # justo el tipo de fallo que produce una excepción dentro de un
        # callback ctypes (no es una excepción Python normal que Qt pueda
        # atrapar). El refresco sigue disponible a demanda con "↻"
        # (_refresh_screenshots), que corre solo cuando el usuario lo pide,
        # no en la ruta caliente de "empezar a grabar".

        # Use the thumbnail the user clicked as the single source of truth.
        # This guarantees that the selected image, the recorded area, and the
        # red border all refer to the exact same physical screen.
        screen = self._screen_selector.selected_screen() or self._resolve_screen()
        if not screen:
            self._set_status('⚠  No se encontró la pantalla.', '#f38ba8')
            return

        # Re-enumerate: Windows may have renamed the device ("N- " prefix)
        # since the id was saved, and ffmpeg needs the exact current name.
        self._mics, self._sys_devs = get_audio_devices()
        mic = resolve_mic_id(self._config.rec_mic_id, self._mics)
        if not mic:
            self._set_status(
                '⚠  El micrófono es obligatorio: no se detectó ninguno.', '#f38ba8')
            return
        self._config.rec_mic_id = mic
        sys_audio = self._config.rec_sys_id or None
        self._current_output = self._build_output_path()
        self._trans_text = ''
        self._sum_text   = ''
        self._trans_done = False
        self._sum_done   = False
        self._reset_meeting_state()

        # Prefer index-based lookup (O(1), same session) then fall back to
        # name match in case screens were reconnected since _load_devices ran.
        qt_screens = QApplication.screens()
        if screen.index < len(qt_screens) and qt_screens[screen.index].name() == screen.name:
            qt_screen = qt_screens[screen.index]
        else:
            qt_screen = next(
                (s for s in qt_screens if s.name() == screen.name),
                QApplication.primaryScreen(),
            )
        self._rec_screen_geo = qt_screen.geometry()

        import logging
        _log = logging.getLogger('recorder')
        _log.info('=== Recording start ===')
        _log.info('User selected: index=%d, name=%r, label=%r',
                  screen.index, screen.name, screen.label())
        _log.info('Qt screen found: index=%s, name=%r, geometry=%s',
                  next((i for i, s in enumerate(qt_screens) if s is qt_screen), '?'),
                  qt_screen.name(), qt_screen.geometry())
        _log.info('Recording output: %s', self._current_output)

        self._recorder.start(screen, self._current_output, mic=mic, sys_audio=sys_audio)

    def _reset_meeting_state(self):
        """Clears everything that belongs to ONE meeting (customer, PQR state,
        results window). Without this a second recording in the same session
        went to the previous customer and never created its own PQR.

        A customer picked BEFORE the first recording is kept: it is only cleared
        once a previous meeting has finished (``_meeting_finished``)."""
        if self._meeting_finished:
            self._selected_customer = None
            self._customer_selected_lbl.setText('⚠  Ningún cliente seleccionado')
            self._customer_selected_lbl.setStyleSheet(
                'color:#fb923c; font-size:12px; font-weight:bold;')
            self._customer_results.clear()
            self._customer_search_edit.clear()
            self._appt_combo.blockSignals(True)
            self._appt_combo.setCurrentIndex(0)
            self._appt_combo.blockSignals(False)
        self._meeting_finished = False
        self._pqr_pending = False
        self._pqr_id = None
        self._pqr_partial_id = None
        # Do not reuse the previous results window (it would receive this
        # meeting's summary/PQR status); keep it open for the user to read.
        self._results_win = None
        _log.info('Meeting state reset (customer=%s)',
                  self._selected_customer.id if self._selected_customer else None)

    # ── Recorder signals ──────────────────────────────────────────

    def _on_rec_started(self):
        self.hide()
        self._show_indicator()

    def _on_rec_paused(self):
        if self._indicator:
            self._indicator.set_paused(True)
        if self._border:
            self._border.set_paused(True)

    def _on_rec_resumed(self):
        if self._indicator:
            self._indicator.set_paused(False)
        if self._border:
            self._border.set_paused(False)

    def _on_rec_finished(self, path: str):
        if self._indicator:
            self._indicator.close()
            self._indicator = None
        if self._border:
            self._border.close()
            self._border = None
        self._meeting_finished = True
        _log.info('Recording finished: %s (exists=%s)', path, os.path.exists(path))
        self._set_status('✓ Grabación guardada. Transcribiendo…', '#4ade80')
        # The window is hidden while recording; show it so the user sees that the
        # minutes are being generated instead of an apparently dead app.
        self.show()
        self._start_transcription(path)

    def _on_rec_error(self, msg: str):
        if self._indicator:
            self._indicator.close()
            self._indicator = None
        if self._border:
            self._border.close()
            self._border = None
        self.show()
        self.raise_()
        self.activateWindow()
        self._set_status(f'✗ Error: {msg[:120]}', '#f38ba8')
        # The status bar is easy to miss (the window was hidden while
        # recording) — tell the user explicitly instead of returning silently
        # to the start screen.
        from PyQt6.QtWidgets import QMessageBox
        QMessageBox.warning(
            self, 'Error al finalizar la grabación',
            'No se pudo finalizar la grabación de la reunión.\n\n'
            f'{msg[:600]}')

    # ── Indicator ─────────────────────────────────────────────────

    def _show_indicator(self):
        from ui.recording_indicator import RecordingIndicator
        from ui.recording_border import RecordingBorderOverlay
        self._indicator = RecordingIndicator()
        self._indicator.pause_clicked.connect(self._on_indicator_pause)
        self._indicator.stop_clicked.connect(self._on_indicator_stop)
        self._indicator.show()

        geo = self._rec_screen_geo
        self._border = RecordingBorderOverlay(geo)
        self._border.show()
        # Reapply geometry after show() so Windows creates the native window
        # in the correct per-monitor DPI context (relevant for mixed-DPI setups).
        self._border.setGeometry(geo)
        self._indicator.raise_()   # keep the floating control above the border

    def is_recording(self) -> bool:
        """True while a recording is in progress (including paused/stopping)."""
        return self._recorder.state != 'idle'

    def is_busy(self) -> bool:
        """True while closing the app would lose work from a meeting."""
        if self.is_recording() or self._pqr_pending:
            return True
        workers = (self._transcriber, self._summarizer,
                   self._pqr_thread, self._task_scheduler_thread)
        return any(w is not None and w.isRunning() for w in workers)

    def focus_recording(self):
        """Bring the floating recording controls to the front."""
        if self._indicator:
            self._indicator.show()
            self._indicator.raise_()
            self._indicator.activateWindow()

    def _on_indicator_pause(self):
        if self._recorder.state == 'recording':
            self._recorder.pause()
        else:
            self._recorder.resume()

    def _on_indicator_stop(self):
        if self._recorder.state not in ('recording', 'pausing', 'paused'):
            return   # already stopping (double click) or idle
        if self._indicator:
            self._indicator._clock.stop()
            self._indicator.set_stopping()
        self._recorder.stop()

    # ── Transcription & Summary ───────────────────────────────────

    def _start_transcription(self, path: str):
        _log.info('Transcription: starting for %s', path)
        self._transcriber = TranscriberThread(path, self)
        self._transcriber.progress.connect(lambda msg: self._set_status(msg, '#89b4fa'))
        self._transcriber.done.connect(self._on_trans_done)
        self._transcriber.error.connect(self._on_trans_error)
        self._transcriber.start()

    def _on_trans_done(self, text: str):
        _log.info('Transcription: finished (%d chars)', len(text))
        self._trans_text = text
        self._trans_done = True
        txt_path = os.path.splitext(self._current_output)[0] + '_transcripcion.txt'
        try:
            with open(txt_path, 'w', encoding='utf-8') as f:
                f.write(text)
        except Exception:
            pass
        self._start_summary(text)
        self._check_open_results()

    def _on_trans_error(self, msg: str):
        _log.error('Transcription: error reported to UI: %s', msg)
        self._trans_text = f'Error en transcripción:\n{msg}'
        self._trans_done = True
        self._check_open_results()
        # No summary will follow: still create the PQR (with the recording and
        # the error notice) so the meeting is never lost.
        self._create_pqr()

    def _start_summary(self, transcription: str):
        _log.info('Summary: starting (%d chars of transcript)', len(transcription))
        self._summarizer = SummarizerThread(transcription, self)
        self._summarizer.progress.connect(lambda msg: self._set_status(msg, '#89b4fa'))
        self._summarizer.done.connect(self._on_sum_done)
        self._summarizer.error.connect(self._on_sum_error)
        self._summarizer.start()

    def _on_sum_done(self, text: str):
        _log.info('Summary: finished (%d chars)', len(text))
        self._sum_text = text
        self._sum_done = True
        sum_path = os.path.splitext(self._current_output)[0] + '_resumen.txt'
        try:
            with open(sum_path, 'w', encoding='utf-8') as f:
                f.write(text)
        except Exception:
            pass
        # If results window is already open, update it live
        if self._results_win and self._results_win.isVisible():
            self._results_win.update_summary(text)
        else:
            self._check_open_results()
        self._create_pqr()
        self._start_task_extraction(text)

    # ── Tareas resultantes (core/task_extractor.py + core/task_scheduler.py) ──

    def _start_task_extraction(self, summary_text: str):
        if self._task_extractor_thread and self._task_extractor_thread.isRunning():
            return
        self._task_extractor_thread = TaskExtractorThread(summary_text, self)
        self._task_extractor_thread.done.connect(self._on_tasks_extracted)
        self._task_extractor_thread.error.connect(self._on_tasks_extraction_failed)
        self._task_extractor_thread.start()

    def _on_tasks_extracted(self, tasks: list):
        if self._results_win:
            self._results_win.set_tasks(tasks)

    def _on_tasks_extraction_failed(self, msg: str):
        if self._results_win:
            self._results_win.set_tasks_error(msg)

    def _on_schedule_tasks_requested(self, tasks: list):
        """El asesor ya revisó y confirmó estas tareas en la ventana de
        resultados (_TaskRow) — acá se busca hueco real en su agenda de los
        próximos días y se crea la cita, ver core/task_scheduler.py."""
        if not self._selected_customer:
            if self._results_win:
                self._results_win.set_scheduling_status(
                    '⚠  Elige primero el cliente de esta reunión (sección Cliente, arriba).',
                    '#fb923c')
            self.show()
            self.raise_()
            self.activateWindow()
            return
        if self._task_scheduler_thread and self._task_scheduler_thread.isRunning():
            return

        client = GoujanaClient(self._config.server_url, self._config.api_token, self._config.timezone)
        try:
            calendar_id = client.get_calendar_id(self._config.user_id)
        except Exception as e:
            if self._results_win:
                self._results_win.set_scheduling_status(
                    f'✗  No se pudo obtener tu calendario: {e}', '#f38ba8')
            return

        self._task_scheduler_thread = TaskSchedulerThread(
            client, self._config.user_id, calendar_id, self._selected_customer.id,
            tasks, pqr_id=self._pqr_id, parent=self)
        self._task_scheduler_thread.progress.connect(self._on_task_schedule_progress)
        self._task_scheduler_thread.task_scheduled.connect(self._on_task_scheduled)
        self._task_scheduler_thread.task_failed.connect(self._on_task_schedule_failed)
        self._task_scheduler_thread.done.connect(self._on_tasks_scheduling_done)
        self._task_scheduler_thread.start()

    def _on_task_schedule_progress(self, msg: str):
        if self._results_win:
            self._results_win.set_scheduling_status(msg, '#89b4fa')

    def _on_task_scheduled(self, task: dict):
        if self._results_win:
            self._results_win.mark_task_scheduled(
                task['_row_index'], task['start'], task['end'], task['appointment_id'])

    def _on_task_schedule_failed(self, task: dict, msg: str):
        if self._results_win:
            self._results_win.mark_task_failed(task['_row_index'], msg)

    def _on_tasks_scheduling_done(self):
        if self._results_win:
            self._results_win.set_scheduling_status('✓  Listo.', '#4ade80')

    # ── PQR (crm_s.requestscomplaints) ──────────────────────────────

    def _create_pqr(self):
        """Crea el PQR de la reunión con resumen+transcripción y la grabación
        adjunta en un comentario, ver core/pqr_client.py.

        Requiere un cliente ya seleccionado. Si la transcripción o el resumen
        fallaron, el PQR se crea igual (estado "En proceso", prioridad alta)
        con la grabación adjunta y un aviso del error, para que la reunión
        nunca se pierda. También se usa como "Reintentar" desde la ventana de
        resultados (si el PQR ya existía pero la grabación no subió, solo
        reenvía el comentario con el adjunto).
        """
        if self._pqr_id is not None:
            _log.info('PQR: already created (#%s), skipping', self._pqr_id)
            return
        if not self._selected_customer:
            # Se pide DESPUÉS de grabar, no antes de empezar. Deja la creación
            # del PQR en espera y trae la ventana al frente (normalmente está
            # oculta desde que arrancó la grabación, ver _on_rec_started) para
            # que el profesional elija el cliente — _on_customer_picked/
            # _on_appt_combo_changed reintentan solos en cuanto lo haga.
            _log.info('PQR: waiting for the user to pick a customer')
            self._pqr_pending = True
            self.show()
            self.raise_()
            self.activateWindow()
            self._report_pqr_status(
                '⚠  Elige el cliente de esta reunión para crear el PQR (arriba, sección Cliente).',
                '#fb923c')
            return
        if self._pqr_thread and self._pqr_thread.isRunning():
            return

        trans_failed = self._trans_text.startswith('Error en transcripción')
        sum_failed = self._sum_text.startswith('Error al generar resumen')
        if trans_failed and not self._sum_text:
            sum_failed = True   # no summary can exist without a transcript
        incomplete = trans_failed or sum_failed
        _log.info('PQR: start (customer=%s, trans_failed=%s, sum_failed=%s, retry_of=%s)',
                  self._selected_customer.id, trans_failed, sum_failed, self._pqr_partial_id)

        customer = self._selected_customer
        when = datetime.now().strftime('%Y-%m-%d %H:%M')
        title = f'Acta de reunión — {customer.full_name} — {when}'
        comment_text = 'Grabación completa de la reunión adjunta.'
        if not incomplete:
            description = build_pqr_description(self._sum_text, self._trans_text)
        else:
            notice = ('<p><strong>⚠ Esta acta se generó incompleta: falló el procesamiento '
                      'automático. La grabación completa está adjunta en el comentario.</strong></p>')
            if trans_failed:
                notice += f'<pre>{self._html_escape(self._trans_text)}</pre>'
                description = notice
            else:
                description = (notice + f'<pre>{self._html_escape(self._sum_text)}</pre>\n<hr />\n'
                               + transcript_to_html(self._trans_text))
            title += ' (incompleta)'
            comment_text = ('Grabación completa de la reunión adjunta. '
                            'El resumen/transcripción automáticos fallaron: revisar el video.')

        pqr_client = PQRClient(self._config.server_url, self._config.api_token)
        self._pqr_thread = _PQRCreationThread(
            pqr_client, customer.id, title, description,
            comment_text=comment_text,
            attach_path=self._current_output,
            causing_by=int(self._config.user_id) if self._config.user_id else None,
            state=STATE_EN_PROCESO if incomplete else None,
            priority=PRIORITY_ALTA if incomplete else None,
            existing_pqr_id=self._pqr_partial_id,
            parent=self)
        self._pqr_thread.done.connect(self._on_pqr_done)
        self._pqr_thread.fail.connect(self._on_pqr_fail)
        self._report_pqr_status('☁  Creando PQR de la reunión…', '#89b4fa', retry=False)
        self._pqr_thread.start()

    @staticmethod
    def _html_escape(text: str) -> str:
        from html import escape
        return escape(text or '')

    def _report_pqr_status(self, text: str, color: str, retry: bool = False):
        """El recorder suele estar oculto en este punto (ver _on_rec_finished):
        si la ventana de resultados ya está abierta, es ahí donde el usuario
        realmente lo va a ver."""
        self._set_status(text, color)
        if self._results_win and self._results_win.isVisible():
            self._results_win.set_pqr_status(text, color)
            self._results_win.set_pqr_retry_visible(retry)

    def _on_pqr_done(self, pqr_id: int):
        self._pqr_id = pqr_id
        self._pqr_partial_id = None
        self._report_pqr_status(
            f'✓  PQR #{pqr_id} creado con el resumen, la transcripción y la grabación.', '#4ade80')

    def _on_pqr_fail(self, msg: str):
        partial = getattr(self._pqr_thread, 'created_pqr_id', None)
        if partial:
            # The PQR exists but the recording did not upload: remember its id
            # so "Reintentar" only re-sends the attachment (no duplicate PQR).
            self._pqr_partial_id = partial
            text = (f'✗  El PQR #{partial} se creó pero no se pudo adjuntar la grabación '
                    f'({msg[:120]}). La grabación sigue guardada en: {self._current_output}')
        else:
            text = (f'✗  No se pudo crear el PQR: {msg[:150]}. '
                    f'La grabación sigue guardada en: {self._current_output}')
        self._report_pqr_status(text, '#f38ba8', retry=True)

    def _on_sum_error(self, msg: str):
        _log.error('Summary: error reported to UI: %s', msg)
        self._sum_text = f'Error al generar resumen:\n{msg}'
        self._sum_done = True
        if self._results_win and self._results_win.isVisible():
            self._results_win.update_summary(self._sum_text)
        else:
            self._check_open_results()
        # Transcript is fine: create the PQR with it and the recording anyway.
        self._create_pqr()

    def _check_open_results(self):
        """Open results window as soon as transcription is ready (don't wait for summary)."""
        if not self._trans_done:
            return
        if self._results_win and self._results_win.isVisible():
            return
        from ui.recording_results import RecordingResultsWindow
        self._results_win = RecordingResultsWindow(
            self._current_output,
            self._trans_text,
            self._sum_text or 'Generando resumen…',
        )
        self._results_win.schedule_tasks_requested.connect(self._on_schedule_tasks_requested)
        self._results_win.retry_pqr_requested.connect(self._create_pqr)
        self._results_win.show()

    def _open_log(self):
        import subprocess as _sp
        if not LOG_PATH.exists():
            self._set_status(f'Log aún no existe: {LOG_PATH}', '#fb923c')
            return
        if sys.platform == 'win32':
            _sp.Popen(['explorer', '/select,', str(LOG_PATH)])
        else:
            _sp.Popen(['xdg-open', str(LOG_PATH.parent)])
