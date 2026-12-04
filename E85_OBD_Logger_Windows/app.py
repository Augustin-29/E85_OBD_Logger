"""E85 OBD Logger v2.0 — Interface Windows PyQt6 cohérente avec E85 Stage 1 Studio.

Fonctionnalités :
- Design sombre technique identique au site web (`#0b0f16` / `#101723` / `#151e2d` / `#10b981`),
  barre de titre sombre intégrée (sans bordure Windows blanche), icône personnalisée `E85`, zéro emoji.
- Interfaces supportées :
  1. J2534 PassThru VCI (Scanmatik 2 Pro / SM2 Pro + OpenPort / Mini-VCI / Godiag / etc.,
     DLL 64-bit directe ET DLL 32-bit automatique via `bridge32/sm2_bridge32.exe`).
  2. ELM327 Bluetooth Low Energy / BLE 4.0–5.0 sans port COM (`bleak`).
  3. ELM327 USB / Bluetooth Classic (port COM virtuel via `pyserial`).
  4. ELM327 Wi-Fi TCP (`192.168.0.10:35000`).
  5. Simulateur démarrage à froid E85 intégré (test hors-ligne).
- Lecture Lambda large bande renforcée (OBD `0134` / `0124` / `0144` testés directement,
  + BMW/MINI D-CAN `22 F4 34` et Bosch MEV17.2 `LAMSONI 22 5A 50` en J2534).
- Correctif PSA Euro-2/3 Non-Mux (`0100` incomplet + fallback bloc KWP2000 `21 A0` en J2534).
- Exporte en `.e85log.json` (`e85_obd_log_v1`) + `.csv` dans `Documents\\E85_OBD_Logs`.
- Confidentialité : aucun VIN lu ni enregistré.
"""

import ctypes
import os
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QEvent, QObject, QPoint, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSizeGrip,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from elm327 import Elm327Client, HAS_BLE, HAS_SERIAL, list_serial_ports, scan_ble_devices
from j2534_client import J2534Client, discover_j2534_devices
from logger_core import APP_VERSION, SessionRecorder

# Palette identique a E85_Web_Studio/static/style.css
COL_BG = "#0b0f16"
COL_TOP = "#101723"
COL_BG2 = "#111824"
COL_SURF = "#151e2d"
COL_SURF2 = "#1d293d"
COL_BORDER = "#25334a"
COL_BORDER_HI = "#384d6e"
COL_TEXT = "#eef2f7"
COL_MUTED = "#93a4bc"
COL_DIM = "#64748b"
COL_ACCENT = "#10b981"
COL_OK = "#22c55e"
COL_INFO = "#38bdf8"
COL_WARN = "#f59e0b"
COL_ERR = "#ef4444"
COL_PURPLE = "#a78bfa"

SESSION_TYPES = [
    ("Démarrage à froid", "cold_start"),
    ("Ralenti / montée en température", "idle_warmup"),
    ("Conduite mixte / croisière", "cruise"),
    ("Pleine charge (WOT)", "wot"),
]

FUEL_TYPES = [
    ("E85 hiver (E65 – E75)", "E85_winter"),
    ("E85 été (E75 – E85)", "E85"),
    ("Mélange ~E50", "E50"),
    ("SP98 / SP95", "SP98"),
    ("Autre", "other"),
]

ENGINE_CODES = ["TU5JP4", "EW10J4", "EP6", "EP6DT", "B38", "Autre"]

START_FEELINGS = [
    ("Franc et stable", "clean"),
    ("Un peu long au démarreur", "long"),
    ("Broute après accroche", "rough"),
    ("A calé puis redémarré", "stall"),
    ("Très difficile", "very_hard"),
]

J2534_BUS_MODES = [
    ("Auto (CAN 500k → K-Line P7)", "auto"),
    ("CAN / D-CAN 500 kbps", "can"),
    ("K-Line KWP2000 Fast (Pin 7)", "kwp_fast"),
    ("K-Line ISO 9141 5-Baud (Pin 7)", "iso_5baud"),
]


def _asset_path(*parts: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, *parts)
    if os.path.exists(p):
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), *parts)


def _default_log_dir() -> str:
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    base = docs if os.path.isdir(docs) else os.path.expanduser("~")
    return os.path.join(base, "E85_OBD_Logs")


def _parse_opt_float(text: str) -> Optional[float]:
    s = (text or "").strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _apply_win11_dwm(hwnd: int) -> None:
    """Apply subtle Windows 11 rounded corners & dark shadow on frameless window."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        dwm = ctypes.windll.dwmapi
        val_dark = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 20, ctypes.byref(val_dark), 4)
        # DWMWCP_ROUND = 2 (Windows 11 rounded corners)
        val_round = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 33, ctypes.byref(val_round), 4)
        # Subtle dark border color matching #25334a (COLORREF = 0x00BBGGRR)
        val_border = ctypes.c_int(0x004A3325)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 34, ctypes.byref(val_border), 4)
    except Exception:
        pass


def _build_app_icon() -> QIcon:
    ico = _asset_path("assets", "e85_icon.ico")
    if os.path.exists(ico):
        return QIcon(ico)
    png = _asset_path("assets", "e85_icon.png")
    if os.path.exists(png):
        return QIcon(png)
    # Vector fallback if assets folder is absent
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor(COL_ACCENT))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setPen(QColor("#06101c"))
    f = QFont("Segoe UI", 22, QFont.Weight.Black)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignmentFlag.AlignCenter, "E85")
    p.end()
    return QIcon(pm)


def _draw_vec_icon(kind: str, color: str = COL_TEXT, size: int = 14) -> QIcon:
    pm = QPixmap(size * 2, size * 2)
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    s = float(size)
    if kind == "min":
        p.drawLine(int(s * 0.22), int(s * 0.55), int(s * 0.78), int(s * 0.55))
    elif kind == "max":
        p.drawRoundedRect(QRectF(s * 0.22, s * 0.22, s * 0.56, s * 0.56), 1.5, 1.5)
    elif kind == "close":
        p.drawLine(int(s * 0.25), int(s * 0.25), int(s * 0.75), int(s * 0.75))
        p.drawLine(int(s * 0.75), int(s * 0.25), int(s * 0.25), int(s * 0.75))
    elif kind == "rec":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawEllipse(QRectF(s * 0.22, s * 0.22, s * 0.56, s * 0.56))
    elif kind == "stop":
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        p.drawRoundedRect(QRectF(s * 0.24, s * 0.24, s * 0.52, s * 0.52), 2.0, 2.0)
    elif kind == "flag":
        p.drawLine(int(s * 0.26), int(s * 0.18), int(s * 0.26), int(s * 0.84))
        path = QPainterPath()
        path.moveTo(s * 0.26, s * 0.20)
        path.lineTo(s * 0.78, s * 0.34)
        path.lineTo(s * 0.26, s * 0.52)
        p.drawPath(path)
    elif kind == "folder":
        path = QPainterPath()
        path.moveTo(s * 0.14, s * 0.32)
        path.lineTo(s * 0.14, s * 0.78)
        path.lineTo(s * 0.86, s * 0.78)
        path.lineTo(s * 0.86, s * 0.36)
        path.lineTo(s * 0.50, s * 0.36)
        path.lineTo(s * 0.40, s * 0.24)
        path.lineTo(s * 0.14, s * 0.24)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "refresh":
        p.drawArc(QRectF(s * 0.18, s * 0.18, s * 0.64, s * 0.64), 35 * 16, 285 * 16)
        p.drawLine(int(s * 0.78), int(s * 0.18), int(s * 0.78), int(s * 0.40))
        p.drawLine(int(s * 0.78), int(s * 0.40), int(s * 0.58), int(s * 0.38))
    p.end()
    return QIcon(pm)


QSS = f"""
QWidget {{
    color: {COL_TEXT};
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 12px;
}}
#RootFrame {{
    background-color: {COL_BG};
    border: 1px solid {COL_BORDER};
}}
#TopBar {{
    background-color: {COL_TOP};
    border-bottom: 1px solid {COL_BORDER};
}}
#BrandLogo {{
    background-color: {COL_ACCENT};
    color: #06101c;
    font-weight: 900;
    font-size: 13px;
    border-radius: 7px;
}}
#BrandTitle {{
    font-size: 14px;
    font-weight: 700;
    color: {COL_TEXT};
}}
#BrandSub {{
    font-size: 11px;
    color: {COL_MUTED};
}}
#BetaTag {{
    background-color: rgba(245, 158, 11, 0.16);
    color: #fbbf24;
    border: 1px solid rgba(245, 158, 11, 0.36);
    border-radius: 4px;
    font-size: 9.5px;
    font-weight: 800;
    padding: 1px 6px;
}}
QFrame.Card {{
    background-color: {COL_BG2};
    border: 1px solid {COL_BORDER};
    border-radius: 10px;
}}
QFrame.KpiCard {{
    background-color: {COL_SURF};
    border: 1px solid {COL_BORDER};
    border-radius: 9px;
}}
QFrame.KpiCard:hover {{
    border-color: {COL_BORDER_HI};
}}
QLabel.SectionNum {{
    background-color: rgba(56, 189, 248, 0.14);
    border: 1px solid rgba(56, 189, 248, 0.38);
    color: {COL_INFO};
    border-radius: 6px;
    font-family: "Consolas", "Cascadia Code", monospace;
    font-size: 11.5px;
    font-weight: 800;
}}
QLabel.SectionTitle {{
    font-size: 13.5px;
    font-weight: 700;
    color: {COL_TEXT};
}}
QLabel.Muted {{
    color: {COL_MUTED};
    font-size: 11.5px;
}}
QLabel.FieldLbl {{
    color: {COL_MUTED};
    font-size: 11px;
    font-weight: 600;
}}
QLabel.KpiLbl {{
    color: {COL_MUTED};
    font-size: 10.5px;
    font-weight: 600;
}}
QLabel.KpiVal {{
    font-family: "Consolas", "Cascadia Code", monospace;
    font-size: 17px;
    font-weight: 800;
}}
QLabel.SafetyStrip {{
    background-color: rgba(245, 158, 11, 0.08);
    border: 1px solid rgba(245, 158, 11, 0.25);
    border-radius: 7px;
    color: #fde68a;
    font-size: 11.5px;
    padding: 6px 10px;
}}
QLabel.StatusPill {{
    background-color: {COL_SURF};
    border: 1px solid {COL_BORDER};
    border-radius: 12px;
    padding: 3px 11px;
    font-size: 11px;
    font-weight: 700;
    color: {COL_MUTED};
}}
QLabel.StatusPill[state="ok"] {{
    border-color: rgba(34, 197, 94, 0.42);
    background-color: rgba(34, 197, 94, 0.12);
    color: #86efac;
}}
QLabel.StatusPill[state="warn"] {{
    border-color: rgba(245, 158, 11, 0.42);
    background-color: rgba(245, 158, 11, 0.12);
    color: #fde68a;
}}
QLabel.StatusPill[state="rec"] {{
    border-color: rgba(239, 68, 68, 0.55);
    background-color: rgba(239, 68, 68, 0.18);
    color: #fecaca;
}}
QLabel.LambdaBadge {{
    background-color: rgba(16, 185, 129, 0.14);
    border: 1px solid rgba(16, 185, 129, 0.36);
    border-radius: 10px;
    color: #6ee7b7;
    font-size: 10.5px;
    font-weight: 700;
    padding: 2px 9px;
}}
QLabel.LambdaBadge[active="false"] {{
    background-color: rgba(148, 163, 184, 0.10);
    border-color: {COL_BORDER};
    color: {COL_MUTED};
}}
QPushButton {{
    background-color: {COL_SURF};
    border: 1px solid {COL_BORDER};
    border-radius: 7px;
    padding: 6px 12px;
    font-weight: 600;
    font-size: 12px;
    color: {COL_TEXT};
}}
QPushButton:hover {{
    background-color: {COL_SURF2};
    border-color: {COL_BORDER_HI};
}}
QPushButton:disabled {{
    color: {COL_DIM};
    background-color: #121a28;
    border-color: #1c2638;
}}
QPushButton.Accent {{
    background-color: {COL_ACCENT};
    border-color: {COL_ACCENT};
    color: #06101c;
    font-weight: 700;
}}
QPushButton.Accent:hover {{
    background-color: #14cc8f;
    border-color: #14cc8f;
}}
QPushButton.Accent:disabled {{
    background-color: #1b3a33;
    border-color: #1b3a33;
    color: #537b71;
}}
QPushButton.Primary {{
    background-color: #152b34;
    border-color: rgba(16, 185, 129, 0.52);
    color: #d1fae5;
}}
QPushButton.Primary:hover {{
    background-color: #183742;
    border-color: {COL_ACCENT};
}}
QPushButton.Danger {{
    background-color: {COL_ERR};
    border-color: {COL_ERR};
    color: #ffffff;
    font-weight: 700;
}}
QPushButton.Danger:hover {{
    background-color: #f85a5a;
}}
QPushButton.Ghost {{
    background-color: transparent;
    border-color: {COL_BORDER};
    color: {COL_MUTED};
}}
QPushButton.Ghost:hover {{
    background-color: {COL_SURF};
    color: {COL_TEXT};
    border-color: {COL_BORDER_HI};
}}
QPushButton.SegBtn {{
    background-color: {COL_SURF};
    border: 1px solid {COL_BORDER};
    border-radius: 6px;
    padding: 5px 11px;
    color: {COL_MUTED};
    font-size: 11.5px;
    font-weight: 600;
}}
QPushButton.SegBtn:hover {{
    color: {COL_TEXT};
    border-color: {COL_BORDER_HI};
}}
QPushButton.SegBtn:checked {{
    background-color: rgba(16, 185, 129, 0.17);
    border-color: {COL_ACCENT};
    color: {COL_TEXT};
}}
QPushButton.WinCtrl {{
    background-color: transparent;
    border: none;
    border-radius: 6px;
    padding: 0px;
    min-width: 30px;
    max-width: 30px;
    min-height: 26px;
    max-height: 26px;
}}
QPushButton.WinCtrl:hover {{
    background-color: {COL_SURF2};
}}
QPushButton.WinCtrlClose {{
    background-color: transparent;
    border: none;
    border-radius: 6px;
    padding: 0px;
    min-width: 30px;
    max-width: 30px;
    min-height: 26px;
    max-height: 26px;
}}
QPushButton.WinCtrlClose:hover {{
    background-color: #dc2626;
}}
QLineEdit, QComboBox, QTextEdit {{
    background-color: {COL_SURF};
    border: 1px solid {COL_BORDER};
    border-radius: 7px;
    padding: 5px 9px;
    color: {COL_TEXT};
    font-size: 12px;
    selection-background-color: {COL_ACCENT};
    selection-color: #06101c;
}}
QLineEdit:focus, QComboBox:focus, QTextEdit:focus {{
    border-color: {COL_ACCENT};
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox::down-arrow {{
    image: url("__CHEVRON__");
    width: 10px;
    height: 6px;
    margin-right: 6px;
}}
QComboBox QAbstractItemView {{
    background-color: {COL_BG2};
    border: 1px solid {COL_BORDER_HI};
    selection-background-color: rgba(16, 185, 129, 0.25);
    selection-color: {COL_TEXT};
    color: {COL_TEXT};
    outline: none;
    padding: 3px;
}}
QCheckBox {{
    spacing: 8px;
    color: {COL_TEXT};
    font-size: 12px;
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid {COL_BORDER_HI};
    background-color: {COL_SURF};
}}
QCheckBox::indicator:checked {{
    background-color: {COL_ACCENT};
    border-color: {COL_ACCENT};
}}
#StatusBar {{
    background-color: {COL_TOP};
    border-top: 1px solid {COL_BORDER};
}}
QDialog {{
    background-color: {COL_BG2};
    border: 1px solid {COL_BORDER_HI};
    border-radius: 10px;
}}
"""


class _Signals(QObject):
    connected = pyqtSignal(int)
    connect_err = pyqtSignal(int, str)
    ble_scanned = pyqtSignal(list)
    ble_err = pyqtSignal(str)
    status = pyqtSignal(str)
    rec_started = pyqtSignal()
    rec_start_err = pyqtSignal(str)
    rec_stopped = pyqtSignal()
    dtcs_ready = pyqtSignal(list, list)
    dtc_err = pyqtSignal(str)
    scan_ready = pyqtSignal(str)
    scan_err = pyqtSignal(str)


class LiveChartWidget(QWidget):
    """Oscilloscope Hi-DPI anti-aliase identique aux courbes de E85_Web_Studio."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(140)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self._tail: List[Dict[str, Any]] = []
        self._events: List[Dict[str, Any]] = []
        self._mode = "rpm"
        self._hover_idx = -1
        self._pad = (58, 18, 14, 24)

    def set_mode(self, mode: str) -> None:
        self._mode = mode
        self.update()

    def set_data(self, tail: List[Dict[str, Any]], events: Optional[List[Dict[str, Any]]] = None) -> None:
        self._tail = tail
        self._events = events or []
        if self._hover_idx >= len(tail):
            self._hover_idx = -1
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if len(self._tail) < 2:
            self._hover_idx = -1
            return
        pl, pr, _, _ = self._pad
        pw = max(1.0, self.width() - pl - pr)
        x = event.position().x()
        if x < pl - 8 or x > self.width() - pr + 8:
            self._hover_idx = -1
        else:
            ratio = max(0.0, min(1.0, (x - pl) / pw))
            self._hover_idx = int(round(ratio * (len(self._tail) - 1)))
        self.update()

    def leaveEvent(self, _event: QEvent) -> None:
        self._hover_idx = -1
        self.update()

    def _series_for_mode(self) -> Tuple[List[Tuple[str, str, List[Optional[float]], bool]], str, int, bool]:
        t = self._tail
        m = self._mode
        if m == "trims":
            return (
                [
                    ("LTFT", COL_INFO, [r.get("ltft_pct") for r in t], True),
                    ("STFT", COL_WARN, [r.get("stft_pct") for r in t], False),
                    (
                        "Total",
                        COL_ACCENT,
                        [
                            (r.get("ltft_pct", 0.0) + r.get("stft_pct", 0.0))
                            if ("ltft_pct" in r or "stft_pct" in r)
                            else None
                            for r in t
                        ],
                        False,
                    ),
                ],
                "%",
                1,
                True,
            )
        if m == "lambda_eq":
            has_lam = any(isinstance(r.get("lambda_eq"), (int, float)) for r in t)
            has_o2 = any(isinstance(r.get("o2_v"), (int, float)) for r in t)
            if not has_lam and has_o2:
                return ([("O2 amont", COL_ACCENT, [r.get("o2_v") for r in t], False)], "V", 3, False)
            return ([("Lambda", COL_ACCENT, [r.get("lambda_eq") for r in t], False)], "λ", 3, False)
        if m == "vbat_v":
            return ([("Batterie", COL_INFO, [r.get("vbat_v") for r in t], False)], "V", 2, False)
        if m == "spark_deg":
            return ([("Avance", COL_PURPLE, [r.get("spark_deg") for r in t], False)], "°", 1, False)
        if m == "clt_c":
            return ([("Temp. eau", COL_WARN, [r.get("clt_c") for r in t], False)], "°C", 1, False)
        return ([("Régime", COL_ACCENT, [r.get("rpm") for r in t], False)], "tr/min", 0, False)

    def paintEvent(self, _event: Any) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())

        # Rounded dark plot background
        p.setBrush(QColor("#0c1320"))
        p.setPen(QPen(QColor(COL_BORDER), 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), 8.0, 8.0)

        if len(self._tail) < 2:
            p.setPen(QColor(COL_MUTED))
            p.setFont(QFont("Segoe UI", 10))
            p.drawText(
                QRectF(0, 0, w, h),
                Qt.AlignmentFlag.AlignCenter,
                "Connectez une interface (ou le mode Simulation) puis démarrez un enregistrement.",
            )
            p.end()
            return

        series, unit, dec, zero_line = self._series_for_mode()
        nums = [float(v) for _, _, vs, _ in series for v in vs if isinstance(v, (int, float))]
        if not nums:
            p.setPen(QColor(COL_MUTED))
            p.setFont(QFont("Segoe UI", 10))
            hint = (
                "Signal Lambda large bande absent sur ce protocole / calculateur."
                if self._mode == "lambda_eq"
                else "Donnée non présente sur cet ECU."
            )
            p.drawText(QRectF(0, 0, w, h), Qt.AlignmentFlag.AlignCenter, hint)
            p.end()
            return

        lo, hi = min(nums), max(nums)
        if zero_line:
            lo, hi = min(lo, 0.0), max(hi, 0.0)
        if self._mode == "lambda_eq":
            if unit == "V":
                lo = min(lo, 0.05)
                hi = max(hi, 0.95)
            else:
                lo = min(lo, 0.78)
                hi = max(hi, 1.08)
        span = hi - lo
        mg = span * 0.14 if span > 1e-4 else max(1.0, abs(hi) * 0.1)
        lo -= mg
        hi += mg

        pl, pr, pt, pb = self._pad
        pw, ph = max(10.0, w - pl - pr), max(10.0, h - pt - pb)
        n = len(self._tail)
        x_at = lambda i: pl + (pw * i) / (n - 1)
        y_at = lambda v: pt + ph * (1.0 - (v - lo) / (hi - lo))

        mono = QFont("Consolas", 8)
        p.setFont(mono)

        # Horizontal grid
        for i in range(5):
            y = pt + (ph * i) / 4.0
            val = hi - ((hi - lo) * i) / 4.0
            p.setPen(QPen(QColor("#1c2940"), 1.0))
            p.drawLine(int(pl), int(y), int(pl + pw), int(y))
            p.setPen(QColor("#8ea3c2"))
            p.drawText(QRectF(4, y - 7, pl - 11, 14), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, f"{val:.{dec}f}")

        # Time axis ticks
        t0_ms = self._tail[0].get("t_ms", 0)
        t1_ms = self._tail[-1].get("t_ms", 0)
        for i in range(6):
            x = pl + (pw * i) / 5.0
            t_s = (t0_ms + (t1_ms - t0_ms) * i / 5.0) / 1000.0
            p.setPen(QColor("#8ea3c2"))
            p.drawText(QRectF(x - 24, pt + ph + 4, 48, 16), Qt.AlignmentFlag.AlignCenter, f"{t_s:.1f}s")

        # Zero / stoichiometric reference line (1.000 λ wideband or 0.450 V narrowband O2)
        ref_val = 0.0 if zero_line else ((0.45 if unit == "V" else 1.0) if self._mode == "lambda_eq" else None)
        if ref_val is not None and lo < ref_val < hi:
            yr = y_at(ref_val)
            pen_r = QPen(QColor(148, 163, 184, 130), 1.2, Qt.PenStyle.DashLine)
            p.setPen(pen_r)
            p.drawLine(int(pl), int(yr), int(pl + pw), int(yr))

        # Auto/manual event markers within window
        if t1_ms > t0_ms:
            for ev in self._events:
                et = ev.get("t_ms", -1)
                if t0_ms <= et <= t1_ms:
                    ex = pl + pw * (et - t0_ms) / float(t1_ms - t0_ms)
                    col_ev = COL_ERR if ev.get("kind") in ("stall", "misfire_felt") else (COL_WARN if "crank" in str(ev.get("kind")) else COL_ACCENT)
                    p.setPen(QPen(QColor(col_ev), 1.0, Qt.PenStyle.DotLine))
                    p.drawLine(int(ex), int(pt), int(ex), int(pt + ph))

        # Plot series with soft gradient fill for single-series charts
        single_fill = len(series) == 1
        for _, col_hex, vs, dashed in series:
            col = QColor(col_hex)
            path = QPainterPath()
            fill_path = QPainterPath()
            started = False
            first_x = 0.0
            last_x = 0.0
            for i, v in enumerate(vs):
                if isinstance(v, (int, float)):
                    x, y = x_at(i), y_at(float(v))
                    if not started:
                        path.moveTo(x, y)
                        if single_fill:
                            fill_path.moveTo(x, pt + ph)
                            fill_path.lineTo(x, y)
                            first_x = x
                        started = True
                    else:
                        path.lineTo(x, y)
                        if single_fill:
                            fill_path.lineTo(x, y)
                    last_x = x
                else:
                    if started and single_fill:
                        fill_path.lineTo(last_x, pt + ph)
                        fill_path.closeSubpath()
                    started = False
            if started and single_fill and last_x > first_x:
                fill_path.lineTo(last_x, pt + ph)
                fill_path.closeSubpath()
                grad = QLinearGradient(0, pt, 0, pt + ph)
                c_top = QColor(col)
                c_top.setAlpha(46)
                c_bot = QColor(col)
                c_bot.setAlpha(2)
                grad.setColorAt(0.0, c_top)
                grad.setColorAt(1.0, c_bot)
                p.fillPath(fill_path, QBrush(grad))

            pen = QPen(col, 2.2)
            if dashed:
                pen.setStyle(Qt.PenStyle.DashLine)
                pen.setWidthF(1.7)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(path)

        # Hover crosshair + tooltip
        if 0 <= self._hover_idx < n:
            hx = x_at(self._hover_idx)
            p.setPen(QPen(QColor(255, 255, 255, 95), 1.0, Qt.PenStyle.DashLine))
            p.drawLine(int(hx), int(pt), int(hx), int(pt + ph))
            lines = [f"t = {self._tail[self._hover_idx].get('t_ms', 0) / 1000.0:.2f} s"]
            for lbl, col_hex, vs, _ in series:
                v = vs[self._hover_idx]
                if isinstance(v, (int, float)):
                    p.setBrush(QColor(col_hex))
                    p.setPen(QPen(QColor("#ffffff"), 1.5))
                    p.drawEllipse(QRectF(hx - 4, y_at(float(v)) - 4, 8, 8))
                    lines.append(f"{lbl} : {float(v):.{dec}f} {unit}")
            tw = 150.0
            th = 16.0 * len(lines) + 12.0
            tx = hx + 12.0 if hx + 12.0 + tw < w - 8 else max(pl + 4, hx - tw - 12.0)
            ty = pt + 6.0
            p.setBrush(QColor(11, 17, 29, 240))
            p.setPen(QPen(QColor(COL_BORDER_HI), 1.0))
            p.drawRoundedRect(QRectF(tx, ty, tw, th), 6.0, 6.0)
            p.setPen(QColor(COL_TEXT))
            for li, ltxt in enumerate(lines):
                p.setPen(QColor(COL_ACCENT if li == 0 else COL_TEXT))
                p.drawText(QRectF(tx + 8, ty + 6 + li * 16, tw - 16, 15), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, ltxt)

        p.end()


class DarkMessageDialog(QDialog):
    """Boite de dialogue sombre sans barre Windows blanche."""

    def __init__(self, parent: QWidget, title: str, body: str, tone: str = "info", confirm: bool = False) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setMaximumWidth(560)
        self.accepted_choice = False

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        t_col = COL_ERR if tone == "err" else (COL_WARN if tone == "warn" else (COL_ACCENT if tone == "ok" else COL_INFO))
        eyebrow = QLabel("ERREUR" if tone == "err" else ("ATTENTION" if tone == "warn" else ("CONFIRMATION" if tone == "ok" else "INFORMATION")))
        eyebrow.setStyleSheet(f"color: {t_col}; font-size: 10px; font-weight: 800; letter-spacing: 0.7px;")
        lay.addWidget(eyebrow)

        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("font-size: 15px; font-weight: 700;")
        lbl_t.setWordWrap(True)
        lay.addWidget(lbl_t)

        lbl_b = QLabel(body)
        lbl_b.setStyleSheet(f"color: #cbd5e1; font-size: 12.5px; line-height: 1.45;")
        lbl_b.setWordWrap(True)
        lbl_b.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(lbl_b)

        row = QHBoxLayout()
        row.addStretch()
        if confirm:
            b_no = QPushButton("Annuler")
            b_no.setProperty("class", "Ghost")
            b_no.clicked.connect(self.reject)
            row.addWidget(b_no)
        b_ok = QPushButton("Continuer" if confirm else "Fermer")
        b_ok.setProperty("class", "Accent" if tone in ("ok", "info") else "Primary")
        b_ok.clicked.connect(self._yes)
        row.addWidget(b_ok)
        lay.addLayout(row)

    def _yes(self) -> None:
        self.accepted_choice = True
        self.accept()


class RawScanDialog(QDialog):
    """Boite de dialogue sombre affichant le rapport brut hex des PIDs / groupes KWP2000 (lecture seule, sans VIN)."""

    def __init__(self, parent: QWidget, report_text: str) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.resize(700, 480)
        self.setMinimumSize(560, 360)
        self._report = report_text

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        ey = QLabel("DIAGNOSTIC BRUT (LECTURE SEULE · AUCUN VIN)")
        ey.setStyleSheet(f"color: {COL_INFO}; font-size: 10px; font-weight: 800; letter-spacing: 0.7px;")
        lay.addWidget(ey)

        hd = QLabel("Scan des PIDs OBD-II et groupes KWP2000 / UDS")
        hd.setStyleSheet("font-size: 15px; font-weight: 700;")
        lay.addWidget(hd)

        sub = QLabel("Vous pouvez copier ce rapport en un clic pour vérifier le décodage d'une variante calculateur.")
        sub.setProperty("class", "Muted")
        lay.addWidget(sub)

        box = QTextEdit()
        box.setReadOnly(True)
        box.setFont(QFont("Consolas", 9))
        box.setPlainText(report_text)
        box.setStyleSheet(
            f"background-color: #0b1220; border: 1px solid {COL_BORDER}; border-radius: 6px; "
            f"color: #dbe7f5; padding: 8px;"
        )
        lay.addWidget(box, 1)

        row = QHBoxLayout()
        self.lbl_copied = QLabel("")
        self.lbl_copied.setStyleSheet(f"color: {COL_ACCENT}; font-size: 11.5px; font-weight: 600;")
        row.addWidget(self.lbl_copied)
        row.addStretch()

        b_copy = QPushButton("Copier le rapport")
        b_copy.setProperty("class", "Primary")
        b_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        b_copy.clicked.connect(self._copy)
        row.addWidget(b_copy)

        b_close = QPushButton("Fermer")
        b_close.setProperty("class", "Accent")
        b_close.setCursor(Qt.CursorShape.PointingHandCursor)
        b_close.clicked.connect(self.accept)
        row.addWidget(b_close)
        lay.addLayout(row)

    def _copy(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._report)
            self.lbl_copied.setText("Rapport copié dans le presse-papiers.")


class PostSaveDialog(QDialog):
    """Modale de validation apres arret (coups de cle, ressenti, note, copie CSV)."""

    def __init__(self, parent: QWidget, is_cold: bool, detected_cranks: int, count: int, duration_s: float) -> None:
        super().__init__(parent)
        self.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setModal(True)
        self.setMinimumWidth(460)
        self.result_data: Optional[Dict[str, Any]] = None
        self._is_cold = is_cold

        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(12)

        ey = QLabel("SAUVEGARDE DU LOG OBD-II")
        ey.setStyleSheet(f"color: {COL_ACCENT}; font-size: 10px; font-weight: 800; letter-spacing: 0.7px;")
        lay.addWidget(ey)

        hd = QLabel(f"Finaliser l'enregistrement ({count} points · {duration_s:.1f} s)")
        hd.setStyleSheet("font-size: 15px; font-weight: 700;")
        lay.addWidget(hd)

        grid = QGridLayout()
        grid.setSpacing(10)
        self.cb_cranks = QComboBox()
        self.cb_cranks.addItems(["1", "2", "3", "4", "5"])
        self.cb_cranks.setCurrentText(str(min(5, max(1, detected_cranks))))

        self.cb_feeling = QComboBox()
        self.cb_feeling.addItems([lbl for lbl, _ in START_FEELINGS])

        if is_cold:
            l1 = QLabel("Nombre de coups de clé")
            l1.setProperty("class", "FieldLbl")
            l2 = QLabel("Ressenti au démarrage")
            l2.setProperty("class", "FieldLbl")
            grid.addWidget(l1, 0, 0)
            grid.addWidget(l2, 0, 1)
            grid.addWidget(self.cb_cranks, 1, 0)
            grid.addWidget(self.cb_feeling, 1, 1)
            grid.setColumnStretch(1, 1)
            lay.addLayout(grid)

        ln = QLabel("Note / comportement constaté (facultatif)")
        ln.setProperty("class", "FieldLbl")
        lay.addWidget(ln)

        self.txt_notes = QTextEdit()
        self.txt_notes.setFixedHeight(84)
        self.txt_notes.setPlaceholderText("Ex : 2 coups de clé à 3 °C, ralenti un peu bas 5 s puis stable…")
        lay.addWidget(self.txt_notes)

        self.chk_csv = QCheckBox("Exporter aussi une copie .csv (en plus du .e85log.json)")
        self.chk_csv.setChecked(True)
        lay.addWidget(self.chk_csv)

        btns = QHBoxLayout()
        btns.addStretch()
        b_can = QPushButton("Ne pas sauvegarder")
        b_can.setProperty("class", "Ghost")
        b_can.clicked.connect(self.reject)
        btns.addWidget(b_can)

        b_save = QPushButton("Enregistrer le log")
        b_save.setProperty("class", "Accent")
        b_save.clicked.connect(self._save)
        btns.addWidget(b_save)
        lay.addLayout(btns)

    def _save(self) -> None:
        feel_map = dict(START_FEELINGS)
        self.result_data = {
            "crank_attempts": int(self.cb_cranks.currentText()) if self._is_cold else None,
            "start_feeling": feel_map.get(self.cb_feeling.currentText(), "") if self._is_cold else "",
            "notes": self.txt_notes.toPlainText().strip()[:500],
            "also_csv": self.chk_csv.isChecked(),
        }
        self.accept()


class LoggerWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"E85 OBD Logger v{APP_VERSION}")
        self.setWindowIcon(_build_app_icon())
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.resize(1180, 780)
        self.setMinimumSize(960, 660)

        self._drag_pos: Optional[QPoint] = None
        self.elm_client = Elm327Client()
        self.j2534_client = J2534Client()
        self.active_client: Any = self.elm_client
        self.recorder = SessionRecorder(self.active_client)
        self.out_dir = _default_log_dir()

        self._j2534_devices: List[Dict[str, Any]] = []
        self._port_map: Dict[str, str] = {}
        self._ble_map: Dict[str, str] = {}
        self._ble_scanning = False
        self._pid_scanning = False
        self._connecting = False
        self._conn_seq = 0
        self._conn_mode = "j2534"

        self.sig = _Signals()
        self.sig.connected.connect(self._on_connected)
        self.sig.connect_err.connect(self._on_connect_err)
        self.sig.ble_scanned.connect(self._on_ble_scanned)
        self.sig.ble_err.connect(self._on_ble_err)
        self.sig.status.connect(self._set_status_text)
        self.sig.rec_started.connect(self._on_rec_started)
        self.sig.rec_start_err.connect(self._on_rec_start_err)
        self.sig.rec_stopped.connect(self._on_rec_stopped)
        self.sig.dtcs_ready.connect(self._on_dtcs_ready)
        self.sig.dtc_err.connect(self._on_dtc_err)
        self.sig.scan_ready.connect(self._on_scan_ready)
        self.sig.scan_err.connect(self._on_scan_err)

        self._build_ui()
        self._refresh_j2534()
        self._refresh_ports()
        # Default to J2534 if SM2 Pro / PassThru driver is installed, else BLE
        if self._j2534_devices:
            self._select_conn_mode("j2534")
        else:
            self._select_conn_mode("ble")

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._ui_tick)
        self._timer.start(180)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        _apply_win11_dwm(int(self.winId()))

    def _msg(self, title: str, body: str, tone: str = "info", confirm: bool = False) -> bool:
        dlg = DarkMessageDialog(self, title, body, tone=tone, confirm=confirm)
        dlg.exec()
        return dlg.accepted_choice

    # -------------------- UI Construction --------------------
    def _build_ui(self) -> None:
        root = QFrame()
        root.setObjectName("RootFrame")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ---- 1. Integrated Dark Topbar (replaces white Windows title bar) ----
        self.topbar = QFrame()
        self.topbar.setObjectName("TopBar")
        self.topbar.setFixedHeight(54)
        tb = QHBoxLayout(self.topbar)
        tb.setContentsMargins(16, 8, 12, 8)
        tb.setSpacing(10)

        logo = QLabel("E85")
        logo.setObjectName("BrandLogo")
        logo.setFixedSize(36, 36)
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tb.addWidget(logo)

        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        t_row = QHBoxLayout()
        t_row.setSpacing(8)
        t_lbl = QLabel("E85 OBD Logger")
        t_lbl.setObjectName("BrandTitle")
        t_row.addWidget(t_lbl)
        beta = QLabel(f"v{APP_VERSION} · BÊTA")
        beta.setObjectName("BetaTag")
        t_row.addWidget(beta)
        t_row.addStretch()
        title_col.addLayout(t_row)

        sub = QLabel("Enregistreur J2534 PassThru & ELM327 — Compatible E85 Stage 1 Studio (aucun VIN lu)")
        sub.setObjectName("BrandSub")
        title_col.addWidget(sub)
        tb.addLayout(title_col)

        tb.addStretch()

        self.lbl_conn_pill = QLabel("●  Déconnecté")
        self.lbl_conn_pill.setProperty("class", "StatusPill")
        self.lbl_conn_pill.setProperty("state", "idle")
        tb.addWidget(self.lbl_conn_pill)

        sep = QFrame()
        sep.setFixedSize(1, 20)
        sep.setStyleSheet(f"background-color: {COL_BORDER}; margin: 0 4px;")
        tb.addWidget(sep)

        b_min = QPushButton()
        b_min.setProperty("class", "WinCtrl")
        b_min.setIcon(_draw_vec_icon("min", COL_MUTED, 13))
        b_min.setToolTip("Réduire")
        b_min.clicked.connect(self.showMinimized)
        tb.addWidget(b_min)

        b_max = QPushButton()
        b_max.setProperty("class", "WinCtrl")
        b_max.setIcon(_draw_vec_icon("max", COL_MUTED, 13))
        b_max.setToolTip("Agrandir / Restaurer")
        b_max.clicked.connect(self._toggle_maximize)
        tb.addWidget(b_max)

        b_cls = QPushButton()
        b_cls.setProperty("class", "WinCtrlClose")
        b_cls.setIcon(_draw_vec_icon("close", COL_TEXT, 13))
        b_cls.setToolTip("Fermer")
        b_cls.clicked.connect(self.close)
        tb.addWidget(b_cls)

        self.topbar.mousePressEvent = self._tb_press  # type: ignore[method-assign]
        self.topbar.mouseMoveEvent = self._tb_move    # type: ignore[method-assign]
        self.topbar.mouseDoubleClickEvent = lambda _e: self._toggle_maximize()  # type: ignore[method-assign]
        outer.addWidget(self.topbar)

        # ---- 2. Main workspace ----
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(18, 14, 18, 12)
        bl.setSpacing(11)

        # Card 1: Interface connexion
        c_conn = QFrame()
        c_conn.setProperty("class", "Card")
        cl = QVBoxLayout(c_conn)
        cl.setContentsMargins(15, 12, 15, 12)
        cl.setSpacing(9)

        h1 = QHBoxLayout()
        n1 = QLabel("1")
        n1.setProperty("class", "SectionNum")
        n1.setFixedSize(24, 24)
        n1.setAlignment(Qt.AlignmentFlag.AlignCenter)
        h1.addWidget(n1)
        t1 = QLabel("Interface de diagnostic")
        t1.setProperty("class", "SectionTitle")
        h1.addWidget(t1)
        h1.addStretch()

        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self._mode_btns: Dict[str, QPushButton] = {}
        for key, lbl in (
            ("j2534", "J2534 VCI (SM2 Pro)"),
            ("ble", "Bluetooth BLE"),
            ("serial", "USB / BT (COM)"),
            ("wifi", "Wi-Fi (TCP)"),
            ("sim", "Simulation"),
        ):
            b = QPushButton(lbl)
            b.setCheckable(True)
            b.setProperty("class", "SegBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _c, k=key: self._select_conn_mode(k))
            self.mode_group.addButton(b)
            self._mode_btns[key] = b
            h1.addWidget(b)
        cl.addLayout(h1)

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(8)
        self.conn_stack = QStackedWidget()
        self.conn_stack.setFixedHeight(34)

        # Page 0: J2534 VCI
        p_j = QWidget()
        pj = QHBoxLayout(p_j)
        pj.setContentsMargins(0, 0, 0, 0)
        pj.setSpacing(6)
        self.cb_j2534 = QComboBox()
        self.cb_j2534.setMinimumWidth(290)
        pj.addWidget(self.cb_j2534, 1)
        self.cb_j2534_bus = QComboBox()
        self.cb_j2534_bus.addItems([x[0] for x in J2534_BUS_MODES])
        self.cb_j2534_bus.setFixedWidth(215)
        pj.addWidget(self.cb_j2534_bus)
        b_jref = QPushButton()
        b_jref.setIcon(_draw_vec_icon("refresh", COL_MUTED, 13))
        b_jref.setToolTip("Actualiser les pilotes J2534")
        b_jref.setFixedWidth(34)
        b_jref.clicked.connect(self._refresh_j2534)
        pj.addWidget(b_jref)
        b_jdll = QPushButton("DLL…")
        b_jdll.setToolTip("Choisir manuellement un fichier DLL J2534 (ex : smj2534.dll)")
        b_jdll.clicked.connect(self._pick_custom_dll)
        pj.addWidget(b_jdll)
        self.conn_stack.addWidget(p_j)

        # Page 1: BLE
        p_b = QWidget()
        pb = QHBoxLayout(p_b)
        pb.setContentsMargins(0, 0, 0, 0)
        pb.setSpacing(6)
        self.cb_ble = QComboBox()
        self.cb_ble.addItem("Cliquez sur « Scanner BLE »…" if HAS_BLE else "Module bleak requis (install_deps.bat)")
        pb.addWidget(self.cb_ble, 1)
        self.btn_scan_ble = QPushButton("Scanner BLE (5 s)")
        self.btn_scan_ble.setProperty("class", "Primary")
        self.btn_scan_ble.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_scan_ble.clicked.connect(self._scan_ble)
        pb.addWidget(self.btn_scan_ble)
        self.conn_stack.addWidget(p_b)

        # Page 2: Serial COM
        p_s = QWidget()
        ps = QHBoxLayout(p_s)
        ps.setContentsMargins(0, 0, 0, 0)
        ps.setSpacing(6)
        self.cb_port = QComboBox()
        ps.addWidget(self.cb_port, 1)
        self.cb_baud = QComboBox()
        self.cb_baud.addItems(["Auto", "38400", "115200", "9600"])
        self.cb_baud.setFixedWidth(92)
        ps.addWidget(self.cb_baud)
        b_sref = QPushButton()
        b_sref.setIcon(_draw_vec_icon("refresh", COL_MUTED, 13))
        b_sref.setFixedWidth(34)
        b_sref.setToolTip("Actualiser les ports COM")
        b_sref.clicked.connect(self._refresh_ports)
        ps.addWidget(b_sref)
        self.conn_stack.addWidget(p_s)

        # Page 3: Wi-Fi
        p_w = QWidget()
        pw = QHBoxLayout(p_w)
        pw.setContentsMargins(0, 0, 0, 0)
        pw.setSpacing(8)
        pw.addWidget(QLabel("Adresse IP"))
        self.ed_wifi_ip = QLineEdit("192.168.0.10")
        self.ed_wifi_ip.setFixedWidth(150)
        pw.addWidget(self.ed_wifi_ip)
        pw.addWidget(QLabel("Port"))
        self.ed_wifi_port = QLineEdit("35000")
        self.ed_wifi_port.setFixedWidth(85)
        pw.addWidget(self.ed_wifi_port)
        pw.addStretch()
        self.conn_stack.addWidget(p_w)

        # Page 4: Simulation
        p_m = QWidget()
        pm = QHBoxLayout(p_m)
        pm.setContentsMargins(0, 0, 0, 0)
        lm = QLabel("Mode démonstration hors-ligne : génère une courbe réaliste de démarrage à froid E85 (démarreur 2,7 s, batterie, LTFT/STFT, Lambda LSU).")
        lm.setProperty("class", "Muted")
        pm.addWidget(lm)
        pm.addStretch()
        self.conn_stack.addWidget(p_m)

        ctrl_row.addWidget(self.conn_stack, 1)

        self.btn_connect = QPushButton("Connecter")
        self.btn_connect.setProperty("class", "Accent")
        self.btn_connect.setMinimumWidth(116)
        self.btn_connect.setFixedHeight(32)
        self.btn_connect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect.clicked.connect(self._toggle_connect)
        ctrl_row.addWidget(self.btn_connect)

        self.btn_read_dtc = QPushButton("Lire DTC")
        self.btn_read_dtc.setEnabled(False)
        self.btn_read_dtc.setFixedHeight(32)
        self.btn_read_dtc.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_read_dtc.clicked.connect(self._read_dtcs_now)
        ctrl_row.addWidget(self.btn_read_dtc)

        self.btn_scan_pids = QPushButton("Scan PIDs")
        self.btn_scan_pids.setProperty("class", "Ghost")
        self.btn_scan_pids.setEnabled(False)
        self.btn_scan_pids.setFixedHeight(32)
        self.btn_scan_pids.setToolTip("Afficher les réponses brutes hex (Mode 01 + PSA KWP2000 21 Cx 80 01, aucun VIN)")
        self.btn_scan_pids.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_scan_pids.clicked.connect(self._scan_pids_now)
        ctrl_row.addWidget(self.btn_scan_pids)
        cl.addLayout(ctrl_row)

        proto_row = QHBoxLayout()
        self.lbl_proto = QLabel("")
        self.lbl_proto.setProperty("class", "Muted")
        proto_row.addWidget(self.lbl_proto, 1)
        self.lbl_lambda_badge = QLabel("Lambda : —")
        self.lbl_lambda_badge.setProperty("class", "LambdaBadge")
        self.lbl_lambda_badge.setProperty("active", "false")
        self.lbl_lambda_badge.setVisible(False)
        proto_row.addWidget(self.lbl_lambda_badge)
        cl.addLayout(proto_row)
        bl.addWidget(c_conn)

        # Card 2: Contexte de l'essai
        c_cfg = QFrame()
        c_cfg.setProperty("class", "Card")
        fl = QVBoxLayout(c_cfg)
        fl.setContentsMargins(15, 11, 15, 11)
        fl.setSpacing(8)

        h2 = QHBoxLayout()
        n2 = QLabel("2")
        n2.setProperty("class", "SectionNum")
        n2.setFixedSize(24, 24)
        n2.setAlignment(Qt.AlignmentFlag.AlignCenter)
        h2.addWidget(n2)
        t2 = QLabel("Contexte de l'essai")
        t2.setProperty("class", "SectionTitle")
        h2.addWidget(t2)
        h2_sub = QLabel("À renseigner avant de tourner la clé (surtout la température extérieure à froid)")
        h2_sub.setProperty("class", "Muted")
        h2.addStretch()
        h2.addWidget(h2_sub)
        fl.addLayout(h2)

        fg = QGridLayout()
        fg.setHorizontalSpacing(10)
        fg.setVerticalSpacing(4)
        headers = [
            "Type d'essai",
            "Temp. extérieure (°C)",
            "Arrêt (heures)",
            "Code moteur",
            "Carburant",
            "Véhicule (facultatif)",
        ]
        for ci, txt in enumerate(headers):
            lb = QLabel(txt)
            lb.setProperty("class", "FieldLbl")
            fg.addWidget(lb, 0, ci)

        self.cb_stype = QComboBox()
        self.cb_stype.addItems([x[0] for x in SESSION_TYPES])
        self.ed_amb = QLineEdit()
        self.ed_amb.setPlaceholderText("Ex : 3.5")
        self.ed_soak = QLineEdit()
        self.ed_soak.setPlaceholderText("Ex : 12")
        self.cb_engine = QComboBox()
        self.cb_engine.addItems(ENGINE_CODES)
        self.cb_fuel = QComboBox()
        self.cb_fuel.addItems([x[0] for x in FUEL_TYPES])
        self.ed_vehicle = QLineEdit()
        self.ed_vehicle.setPlaceholderText("Ex : MINI R55 1.6 VTi / 206 CC")

        fg.addWidget(self.cb_stype, 1, 0)
        fg.addWidget(self.ed_amb, 1, 1)
        fg.addWidget(self.ed_soak, 1, 2)
        fg.addWidget(self.cb_engine, 1, 3)
        fg.addWidget(self.cb_fuel, 1, 4)
        fg.addWidget(self.ed_vehicle, 1, 5)
        fg.setColumnStretch(0, 22)
        fg.setColumnStretch(1, 13)
        fg.setColumnStretch(2, 10)
        fg.setColumnStretch(3, 12)
        fg.setColumnStretch(4, 18)
        fg.setColumnStretch(5, 25)
        fl.addLayout(fg)

        tip = QLabel(
            "Procédure démarrage à froid : Contact ON (moteur coupé) → Connecter → Saisir T° ext → "
            "Démarrer l'enregistrement → Attendre 2 s → Tourner la clé → Laisser tourner 60–90 s → Arrêter et sauvegarder."
        )
        tip.setProperty("class", "SafetyStrip")
        fl.addWidget(tip)
        bl.addWidget(c_cfg)

        # Action bar: Enregistrement + marqueurs
        c_act = QFrame()
        c_act.setProperty("class", "Card")
        al = QHBoxLayout(c_act)
        al.setContentsMargins(14, 9, 14, 9)
        al.setSpacing(8)

        self.btn_rec = QPushButton("  Démarrer l'enregistrement")
        self.btn_rec.setProperty("class", "Accent")
        self.btn_rec.setIcon(_draw_vec_icon("rec", "#06101c", 12))
        self.btn_rec.setEnabled(False)
        self.btn_rec.setFixedHeight(34)
        self.btn_rec.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_rec.clicked.connect(self._toggle_record)
        al.addWidget(self.btn_rec)

        self.btn_mk_crank = QPushButton(" Coup de clé")
        self.btn_mk_crank.setIcon(_draw_vec_icon("flag", COL_WARN, 12))
        self.btn_mk_crank.setEnabled(False)
        self.btn_mk_crank.clicked.connect(lambda: self._mark("crank_manual", "Coup de clé (manuel)"))
        al.addWidget(self.btn_mk_crank)

        self.btn_mk_mis = QPushButton(" Raté / broutage")
        self.btn_mk_mis.setIcon(_draw_vec_icon("flag", COL_ERR, 12))
        self.btn_mk_mis.setEnabled(False)
        self.btn_mk_mis.clicked.connect(lambda: self._mark("misfire_felt", "Raté / broutage ressenti"))
        al.addWidget(self.btn_mk_mis)

        self.btn_mk_wot = QPushButton(" Pleine charge")
        self.btn_mk_wot.setIcon(_draw_vec_icon("flag", COL_ACCENT, 12))
        self.btn_mk_wot.setEnabled(False)
        self.btn_mk_wot.clicked.connect(lambda: self._mark("wot_mark", "Pleine charge (WOT)"))
        al.addWidget(self.btn_mk_wot)

        al.addStretch()

        b_chg = QPushButton("Changer dossier")
        b_chg.setProperty("class", "Ghost")
        b_chg.clicked.connect(self._choose_log_dir)
        al.addWidget(b_chg)

        b_dir = QPushButton(" Dossier logs")
        b_dir.setIcon(_draw_vec_icon("folder", COL_MUTED, 13))
        b_dir.clicked.connect(self._open_log_dir)
        al.addWidget(b_dir)
        bl.addWidget(c_act)

        # 12 KPI cards (6 x 2)
        kg = QGridLayout()
        kg.setSpacing(8)
        specs = [
            ("rpm", "Régime moteur", COL_ACCENT),
            ("vbat_v", "Batterie", COL_INFO),
            ("clt_c", "Temp. eau", COL_WARN),
            ("iat_c", "Temp. air", COL_TEXT),
            ("stft_pct", "STFT (court terme)", COL_WARN),
            ("ltft_pct", "LTFT (long terme)", COL_INFO),
            ("spark_deg", "Avance allumage", COL_PURPLE),
            ("lambda_o2", "Lambda / O2", COL_ACCENT),
            ("load_pct", "Charge moteur", COL_TEXT),
            ("map_rail", "MAP / Rail HP", COL_TEXT),
            ("hz", "Cadence", COL_MUTED),
            ("dur", "Durée / Points", COL_MUTED),
        ]
        self._kpi_vals: Dict[str, QLabel] = {}
        for idx, (key, lbl_txt, col) in enumerate(specs):
            r, c = divmod(idx, 6)
            tile = QFrame()
            tile.setProperty("class", "KpiCard")
            tl = QVBoxLayout(tile)
            tl.setContentsMargins(11, 6, 11, 6)
            tl.setSpacing(1)
            kl = QLabel(lbl_txt)
            kl.setProperty("class", "KpiLbl")
            kv = QLabel("—")
            kv.setProperty("class", "KpiVal")
            kv.setStyleSheet(f"color: {col};")
            tl.addWidget(kl)
            tl.addWidget(kv)
            self._kpi_vals[key] = kv
            kg.addWidget(tile, r, c)
            kg.setColumnStretch(c, 1)
        bl.addLayout(kg)

        # Oscilloscope card
        c_ch = QFrame()
        c_ch.setProperty("class", "Card")
        chl = QVBoxLayout(c_ch)
        chl.setContentsMargins(14, 11, 14, 12)
        chl.setSpacing(8)

        ch_hd = QHBoxLayout()
        ct = QLabel("Courbe temps réel")
        ct.setProperty("class", "SectionTitle")
        ch_hd.addWidget(ct)
        cs = QLabel("Survolez le graphique pour lire les valeurs exactes · derniers 160 points")
        cs.setProperty("class", "Muted")
        ch_hd.addWidget(cs)
        ch_hd.addStretch()

        self.chart_group = QButtonGroup(self)
        self.chart_group.setExclusive(True)
        self._chart_btns: Dict[str, QPushButton] = {}
        for key, lbl in (
            ("rpm", "Régime"),
            ("lambda_eq", "Lambda / O2"),
            ("trims", "Trims (%)"),
            ("vbat_v", "Batterie"),
            ("spark_deg", "Avance"),
            ("clt_c", "Eau (°C)"),
        ):
            b = QPushButton(lbl)
            b.setCheckable(True)
            b.setProperty("class", "SegBtn")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            if key == "rpm":
                b.setChecked(True)
            b.clicked.connect(lambda _c, k=key: self.chart.set_mode(k))
            self.chart_group.addButton(b)
            self._chart_btns[key] = b
            ch_hd.addWidget(b)
        chl.addLayout(ch_hd)

        self.chart = LiveChartWidget()
        chl.addWidget(self.chart, 1)
        bl.addWidget(c_ch, 1)
        outer.addWidget(body, 1)

        # ---- 3. Bottom status bar with resize grip ----
        sb = QFrame()
        sb.setObjectName("StatusBar")
        sb.setFixedHeight(28)
        sbl = QHBoxLayout(sb)
        sbl.setContentsMargins(14, 0, 4, 0)
        self.lbl_status = QLabel(f"Dossier de sortie : {self.out_dir}")
        self.lbl_status.setProperty("class", "Muted")
        sbl.addWidget(self.lbl_status, 1)
        self.lbl_dir_hint = QLabel("Format : e85_obd_log_v1 (.json + .csv)")
        self.lbl_dir_hint.setStyleSheet(f"color: {COL_DIM}; font-size: 10.5px; margin-right: 8px;")
        sbl.addWidget(self.lbl_dir_hint)
        grip = QSizeGrip(self)
        grip.setFixedSize(16, 16)
        sbl.addWidget(grip, 0, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)
        outer.addWidget(sb)

    # -------------------- Frameless window drag/maximize --------------------
    def _tb_press(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self.isMaximized():
                self.showNormal()
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def _tb_move(self, event: QMouseEvent) -> None:
        if self._drag_pos is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def _set_pill(self, text: str, state: str) -> None:
        self.lbl_conn_pill.setText(f"●  {text}")
        self.lbl_conn_pill.setProperty("state", state)
        self.lbl_conn_pill.style().unpolish(self.lbl_conn_pill)
        self.lbl_conn_pill.style().polish(self.lbl_conn_pill)

    def _set_status_text(self, msg: str) -> None:
        self.lbl_status.setText(msg)

    # -------------------- Adapter mode & discovery --------------------
    def _clear_live_display(self) -> None:
        for kv in self._kpi_vals.values():
            kv.setText("—")
        self.chart.set_data([], [])
        if not self.recorder.recording:
            self.recorder.samples = []
            self.recorder.events = []
            self.recorder.latest = {}

    def _mode_hint(self, mode: str) -> str:
        hints = {
            "j2534": "PassThru SAE J2534-1 (Scanmatik 2 Pro / SM2 Pro, OpenPort, Godiag…). Supporte CAN 500k, BMW/MINI D-CAN (Lambda) et K-Line Pin 7 (PSA ME7.4.4 21 Cx 80 01).",
            "ble": "Bluetooth BLE ne crée pas de port COM : activez le Bluetooth PC, mettez le contact et cliquez « Scanner BLE (5 s) » (inutile d'appairer dans Windows)."
            if HAS_BLE
            else "Module bleak non installé : lancez install_deps.bat puis relancez l'application.",
            "serial": "Pour ELM327 USB ou Bluetooth Classic (port COM virtuel). Mettez le contact avant de connecter.",
            "wifi": "Connectez le PC au réseau Wi-Fi de l'ELM327 (en général 192.168.0.10, port 35000).",
            "sim": "Idéal pour tester un log de démarrage à froid et l'importer sur E85 Stage 1 Studio sans véhicule.",
        }
        return hints.get(mode, "")

    def _begin_disconnect(self, status_msg: str = "Interface déconnectée.") -> None:
        """Detach active adapter asynchronously so switching BLE <-> J2534 never blocks or requires a restart."""
        self._conn_seq += 1
        self._connecting = False
        self._pid_scanning = False

        # Detach ELM327 transport immediately (closes BLE handle in background thread, never blocks UI)
        self.elm_client.disconnect(wait=False)
        # Close J2534 in background thread if currently open
        if self.j2534_client.connected or self.j2534_client._be is not None:
            self.j2534_client.connected = False
            threading.Thread(target=self.j2534_client.disconnect, name="j2534-close-bg", daemon=True).start()

        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Connecter")
        self.btn_connect.setProperty("class", "Accent")
        self._restyle(self.btn_connect)
        self.btn_rec.setEnabled(False)
        self.btn_read_dtc.setEnabled(False)
        self.btn_scan_pids.setEnabled(False)
        self.btn_scan_pids.setText("Scan PIDs")
        self.lbl_lambda_badge.setVisible(False)
        self._set_pill("Déconnecté", "idle")
        self.lbl_proto.setText(self._mode_hint(self._conn_mode))
        self._clear_live_display()
        self._set_status_text(status_msg)

    def _select_conn_mode(self, mode: str) -> None:
        if mode != self._conn_mode and self.recorder.recording:
            for k, btn in self._mode_btns.items():
                btn.setChecked(k == self._conn_mode)
            self._msg("Enregistrement en cours", "Arrêtez l'enregistrement avant de changer d'interface.", "warn")
            return

        switched = mode != self._conn_mode
        was_busy = self.active_client.connected or self._connecting
        self._conn_mode = mode
        for k, btn in self._mode_btns.items():
            btn.setChecked(k == mode)
        idx_map = {"j2534": 0, "ble": 1, "serial": 2, "wifi": 3, "sim": 4}
        self.conn_stack.setCurrentIndex(idx_map.get(mode, 0))

        if mode == "j2534" and not self._j2534_devices:
            self._refresh_j2534()

        if switched and was_busy:
            mode_names = {
                "j2534": "J2534 VCI (SM2 Pro)",
                "ble": "Bluetooth BLE",
                "serial": "USB / BT (COM)",
                "wifi": "Wi-Fi (TCP)",
                "sim": "Simulation",
            }
            self._begin_disconnect(
                f"Interface précédente déconnectée — mode {mode_names.get(mode, mode)} prêt, cliquez sur Connecter."
            )
        elif not self.active_client.connected and not self._connecting:
            self.lbl_proto.setText(self._mode_hint(mode))

    def _refresh_j2534(self) -> None:
        self._j2534_devices = discover_j2534_devices()
        self.cb_j2534.clear()
        if self._j2534_devices:
            for d in self._j2534_devices:
                self.cb_j2534.addItem(d["label"], d)
        else:
            self.cb_j2534.addItem("Aucun pilote J2534 détecté (utilisez « DLL… » si installé ailleurs)", None)

    def _pick_custom_dll(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Sélectionner une DLL J2534 PassThru", r"C:\Program Files (x86)", "Bibliothèque DLL (*.dll)"
        )
        if not path:
            return
        entry = {
            "name": os.path.splitext(os.path.basename(path))[0],
            "path": path,
            "bits": 0,
            "label": f"{os.path.basename(path)} ({os.path.dirname(path)})",
        }
        self.cb_j2534.insertItem(0, entry["label"], entry)
        self.cb_j2534.setCurrentIndex(0)

    def _refresh_ports(self) -> None:
        ports = list_serial_ports()
        self._port_map = {lbl: dev for dev, lbl in ports}
        self.cb_port.clear()
        if ports:
            self.cb_port.addItems([lbl for _, lbl in ports])
        else:
            self.cb_port.addItem("Aucun port COM détecté" if HAS_SERIAL else "pyserial manquant")

    def _scan_ble(self) -> None:
        if self._ble_scanning or self.recorder.recording:
            return
        if not HAS_BLE:
            self._msg("Module bleak requis", "Exécutez install_deps.bat (pip install bleak) puis relancez l'application.", "warn")
            return
        self._ble_scanning = True
        self.btn_scan_ble.setEnabled(False)
        self.btn_scan_ble.setText("Scan…")
        self._set_status_text("Recherche des adaptateurs ELM327 Bluetooth BLE (5 s)…")

        def _w() -> None:
            try:
                self.sig.ble_scanned.emit(scan_ble_devices(timeout_s=5.0))
            except Exception as exc:
                self.sig.ble_err.emit(str(exc))

        threading.Thread(target=_w, daemon=True).start()

    def _on_ble_scanned(self, devs: List[Tuple[str, str]]) -> None:
        self._ble_scanning = False
        self.btn_scan_ble.setEnabled(True)
        self.btn_scan_ble.setText("Scanner BLE (5 s)")
        self._ble_map = {lbl: addr for addr, lbl in devs}
        self.cb_ble.clear()
        if devs:
            self.cb_ble.addItems([lbl for _, lbl in devs])
            self._set_status_text(f"{len(devs)} périphérique(s) BLE détecté(s). Sélectionnez votre ELM327 puis cliquez sur Connecter.")
        else:
            self.cb_ble.addItem("Aucun périphérique BLE trouvé")
            self._set_status_text("Aucun périphérique BLE trouvé — vérifiez que le Bluetooth PC est activé et le dongle alimenté.")

    def _on_ble_err(self, msg: str) -> None:
        self._ble_scanning = False
        self.btn_scan_ble.setEnabled(True)
        self.btn_scan_ble.setText("Scanner BLE (5 s)")
        self._set_status_text(f"Erreur scan BLE : {msg}")
        self._msg("Erreur scan Bluetooth BLE", msg, "err")

    # -------------------- Connect / Disconnect --------------------
    def _toggle_connect(self) -> None:
        if self.recorder.recording:
            self._msg("Enregistrement en cours", "Arrêtez l'enregistrement avant de déconnecter l'interface.", "warn")
            return
        if self._connecting:
            self._begin_disconnect("Connexion annulée.")
            return
        if self.active_client.connected:
            self._begin_disconnect("Interface déconnectée.")
            return

        mode = self._conn_mode
        self._conn_seq += 1
        seq = self._conn_seq
        self._connecting = True
        self._clear_live_display()

        # Keep button clickable so user can cancel a slow BLE/K-Line handshake at any time
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Annuler…")
        self.btn_connect.setProperty("class", "Ghost")
        self._restyle(self.btn_connect)
        self._set_pill("Connexion…", "warn")

        j_data = self.cb_j2534.currentData() if mode == "j2534" else None
        j_bus = dict(J2534_BUS_MODES).get(self.cb_j2534_bus.currentText(), "auto")
        ble_lbl = self.cb_ble.currentText()
        ble_addr = self._ble_map.get(ble_lbl, "")
        port_dev = self._port_map.get(self.cb_port.currentText(), "")
        baud_txt = self.cb_baud.currentText()
        wifi_ip = self.ed_wifi_ip.text().strip() or "192.168.0.10"
        wifi_port = self.ed_wifi_port.text().strip() or "35000"
        amb_val = _parse_opt_float(self.ed_amb.text())

        def _worker() -> None:
            try:
                # Non-blocking cleanup of the opposite client so BLE timeouts never block J2534!
                if mode == "j2534":
                    self.elm_client.disconnect(wait=False)
                    self.j2534_client.disconnect()
                    if not j_data or not j_data.get("path"):
                        raise RuntimeError(
                            "Aucun pilote J2534 sélectionné. Installez Scanmatik 2 (smj2534.dll) ou cliquez sur « DLL… »."
                        )
                    self.sig.status.emit(f"Ouverture J2534 ({j_data['name']}) et détection du calculateur…")
                    self.j2534_client.connect(j_data["path"], device_name=j_data["name"], bus_pref=j_bus)
                    chosen: Any = self.j2534_client
                else:
                    if self.j2534_client.connected or self.j2534_client._be is not None:
                        threading.Thread(target=self.j2534_client.disconnect, daemon=True).start()
                    self.elm_client.disconnect(wait=(mode == "ble"))
                    if mode == "ble":
                        if not ble_addr:
                            raise RuntimeError("Cliquez d'abord sur « Scanner BLE (5 s) » et sélectionnez votre ELM327.")
                        clean_name = ble_lbl.replace("[OBD] ", "").split(" — ")[0].strip()
                        self.sig.status.emit(f"Connexion BLE GATT vers {clean_name}…")
                        self.elm_client.connect_ble(ble_addr, name=clean_name)
                    elif mode == "serial":
                        if not port_dev:
                            raise RuntimeError("Sélectionnez un port COM valide (ou passez en mode BLE / J2534 / Simulation).")
                        baud = 0 if baud_txt == "Auto" else int(baud_txt)
                        self.elm_client.connect_serial(port_dev, baudrate=baud)
                    elif mode == "wifi":
                        self.elm_client.connect_wifi(wifi_ip, int(wifi_port))
                    else:
                        self.elm_client.connect_simulator(ambient_temp_c=amb_val if amb_val is not None else 3.5)
                    chosen = self.elm_client

                # If the user cancelled or switched adapter mode while connecting, cleanly discard stale session
                if seq != self._conn_seq:
                    if chosen is self.elm_client:
                        self.elm_client.disconnect(wait=False)
                    else:
                        self.j2534_client.disconnect()
                    return

                self.active_client = chosen
                self.recorder = SessionRecorder(self.active_client)
                self.sig.connected.emit(seq)
            except Exception as exc:
                if seq != self._conn_seq:
                    return
                self.sig.connect_err.emit(seq, str(exc))

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def _restyle(w: QWidget) -> None:
        w.style().unpolish(w)
        w.style().polish(w)

    def _on_connected(self, seq: int) -> None:
        if seq != self._conn_seq:
            return
        self._connecting = False
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Déconnecter")
        self.btn_connect.setProperty("class", "Ghost")
        self._restyle(self.btn_connect)
        self.btn_rec.setEnabled(True)
        self.btn_read_dtc.setEnabled(True)
        self.btn_scan_pids.setEnabled(True)
        tag = "Simulation" if self.active_client.simulated else ("J2534 connecté" if self.active_client is self.j2534_client else "ELM327 connecté")
        self._set_pill(tag, "ok")

        parts = [
            self.active_client.adapter_id,
            self.active_client.protocol,
            f"{len(self.active_client.supported_pids)} PID(s) OBD",
        ]
        psa_grps = getattr(self.active_client, "psa_kwp_groups", None) or []
        psa_var = getattr(self.active_client, "psa_kwp_variant", "")
        psa_id = getattr(self.active_client, "psa_ecu_id", "")
        if psa_grps:
            glbl = ", ".join(f"21{g:02X}" for g in psa_grps)
            fam_tag = "PSA IAW48P2" if psa_var == "iaw48p2" else f"PSA ME7.4.4 {psa_var}"
            parts.append(f"{fam_tag} ({glbl})")
        if psa_id:
            parts.append(psa_id)
        self.lbl_proto.setText("  ·  ".join(p for p in parts if p))

        lam_lbl = getattr(self.active_client, "lambda_label", "")
        has_o2_mode01 = "0114" in (self.active_client.supported_pids or [])
        self.lbl_lambda_badge.setVisible(True)
        lam_btn = self._chart_btns.get("lambda_eq")
        if lam_lbl:
            self.lbl_lambda_badge.setText(f"Lambda : {lam_lbl}")
            self.lbl_lambda_badge.setProperty("active", "true")
            if lam_btn:
                lam_btn.setText("Lambda (λ)")
        elif psa_grps and psa_var != "iaw48p2":
            self.lbl_lambda_badge.setText("Sonde O2 B1S1 via PSA KWP2000 (0–1 V bande étroite)")
            self.lbl_lambda_badge.setProperty("active", "true")
            if lam_btn:
                lam_btn.setText("O2 (V)")
        elif has_o2_mode01:
            self.lbl_lambda_badge.setText("Sonde O2 B1S1 OBD 0114 (0–1 V bande étroite)")
            self.lbl_lambda_badge.setProperty("active", "true")
            if lam_btn:
                lam_btn.setText("O2 (V)")
        else:
            self.lbl_lambda_badge.setText("Lambda large bande : non détecté (O2 B1S1 si dispo)")
            self.lbl_lambda_badge.setProperty("active", "false")
            if lam_btn:
                lam_btn.setText("Lambda / O2")
        self._restyle(self.lbl_lambda_badge)
        self._set_status_text("Interface prête — vous pouvez démarrer l'enregistrement.")

    def _on_connect_err(self, seq: int, msg: str) -> None:
        if seq != self._conn_seq:
            return
        self._connecting = False
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Connecter")
        self.btn_connect.setProperty("class", "Accent")
        self._restyle(self.btn_connect)
        self.btn_rec.setEnabled(False)
        self.btn_read_dtc.setEnabled(False)
        self.btn_scan_pids.setEnabled(False)
        self._set_pill("Erreur", "rec")
        self._set_status_text(f"Échec connexion : {msg.splitlines()[0]}")
        self._msg("Connexion impossible", msg, "err")

    def _read_dtcs_now(self) -> None:
        if not self.active_client.connected or self.recorder.recording or self._pid_scanning:
            return
        self._set_status_text("Lecture des codes défauts (Mode 03 / 07 / PSA 17 FF 00)…")

        def _w() -> None:
            try:
                s, p = self.active_client.read_dtcs()
                self.sig.dtcs_ready.emit(s, p)
            except Exception as exc:
                self.sig.dtc_err.emit(str(exc))

        threading.Thread(target=_w, daemon=True).start()

    def _on_dtcs_ready(self, stored: List[str], pending: List[str]) -> None:
        self._set_status_text("Lecture DTC terminée.")
        txt = (
            f"Codes défauts stockés (Mode 03 / KWP 17) :\n  {', '.join(stored) if stored else 'Aucun'}\n\n"
            f"Codes défauts en attente (Mode 07) :\n  {', '.join(pending) if pending else 'Aucun'}"
        )
        self._msg("Codes défauts OBD-II / KWP2000", txt, "warn" if (stored or pending) else "ok")

    def _on_dtc_err(self, msg: str) -> None:
        self._msg("Erreur lecture DTC", msg, "err")

    def _scan_pids_now(self) -> None:
        if not self.active_client.connected or self.recorder.recording or self._pid_scanning:
            return
        self._pid_scanning = True
        self.btn_scan_pids.setEnabled(False)
        self.btn_scan_pids.setText("Scan…")
        self.btn_read_dtc.setEnabled(False)
        self.btn_rec.setEnabled(False)
        self._set_status_text("Scan brut des PIDs Mode 01 et groupes KWP2000 / UDS en cours…")
        client = self.active_client
        seq = self._conn_seq

        def _w() -> None:
            try:
                rep = client.run_raw_diagnostic_scan()
                if seq == self._conn_seq:
                    self.sig.scan_ready.emit(rep)
            except Exception as exc:
                if seq == self._conn_seq:
                    self.sig.scan_err.emit(str(exc))

        threading.Thread(target=_w, daemon=True).start()

    def _on_scan_ready(self, report: str) -> None:
        self._pid_scanning = False
        self.btn_scan_pids.setText("Scan PIDs")
        if self.active_client.connected and not self.recorder.recording:
            self.btn_scan_pids.setEnabled(True)
            self.btn_read_dtc.setEnabled(True)
            self.btn_rec.setEnabled(True)
        self._set_status_text("Scan brut terminé.")
        dlg = RawScanDialog(self, report)
        dlg.exec()

    def _on_scan_err(self, msg: str) -> None:
        self._pid_scanning = False
        self.btn_scan_pids.setText("Scan PIDs")
        if self.active_client.connected and not self.recorder.recording:
            self.btn_scan_pids.setEnabled(True)
            self.btn_read_dtc.setEnabled(True)
            self.btn_rec.setEnabled(True)
        self._set_status_text(f"Erreur scan PIDs : {msg}")
        self._msg("Erreur scan PIDs", msg, "err")

    # -------------------- Recording --------------------
    def _toggle_record(self) -> None:
        if not self.recorder.recording:
            amb_raw = self.ed_amb.text().strip()
            amb = _parse_opt_float(amb_raw)
            if amb_raw and amb is None:
                self._msg("Température invalide", "Saisissez un nombre valide pour la température extérieure (ex : 3.5).", "warn")
                return
            stype = dict(SESSION_TYPES).get(self.cb_stype.currentText(), "cold_start")
            if stype == "cold_start" and amb is None:
                ok = self._msg(
                    "Température extérieure non renseignée",
                    "Renseigner la température extérieure aide fortement à ajuster les tables de démarrage à froid.\n\nDémarrer l'enregistrement quand même ?",
                    tone="warn",
                    confirm=True,
                )
                if not ok:
                    return
            meta = {
                "type": stype,
                "ambient_temp_c": amb,
                "soak_hours": _parse_opt_float(self.ed_soak.text()),
                "fuel_type": dict(FUEL_TYPES).get(self.cb_fuel.currentText(), "E85_winter"),
                "engine_code": self.cb_engine.currentText(),
                "vehicle": self.ed_vehicle.text().strip()[:120],
            }
            self.btn_rec.setEnabled(False)
            self.btn_rec.setText("  Initialisation…")
            self.btn_read_dtc.setEnabled(False)
            self.btn_scan_pids.setEnabled(False)

            def _sw() -> None:
                try:
                    self.recorder.start(meta, on_status=lambda m: self.sig.status.emit(m))
                    self.sig.rec_started.emit()
                except Exception as exc:
                    self.sig.rec_start_err.emit(str(exc))

            threading.Thread(target=_sw, daemon=True).start()
        else:
            self.btn_rec.setEnabled(False)
            self.btn_rec.setText("  Finalisation…")
            for b in (self.btn_mk_crank, self.btn_mk_mis, self.btn_mk_wot):
                b.setEnabled(False)

            def _ew() -> None:
                self.recorder.stop(on_status=lambda m: self.sig.status.emit(m))
                self.sig.rec_stopped.emit()

            threading.Thread(target=_ew, daemon=True).start()

    def _on_rec_started(self) -> None:
        self.btn_rec.setEnabled(True)
        self.btn_rec.setText("  Arrêter et sauvegarder")
        self.btn_rec.setProperty("class", "Danger")
        self.btn_rec.setIcon(_draw_vec_icon("stop", "#ffffff", 12))
        self._restyle(self.btn_rec)
        for b in (self.btn_mk_crank, self.btn_mk_mis, self.btn_mk_wot):
            b.setEnabled(True)
        self._set_pill("ENREGISTREMENT", "rec")

    def _on_rec_start_err(self, msg: str) -> None:
        self.btn_rec.setEnabled(True)
        self.btn_rec.setText("  Démarrer l'enregistrement")
        self.btn_rec.setProperty("class", "Accent")
        self.btn_rec.setIcon(_draw_vec_icon("rec", "#06101c", 12))
        self._restyle(self.btn_rec)
        self.btn_read_dtc.setEnabled(True)
        self.btn_scan_pids.setEnabled(True)
        self._msg("Erreur démarrage", msg, "err")

    def _on_rec_stopped(self) -> None:
        self.btn_rec.setEnabled(True)
        self.btn_rec.setText("  Démarrer l'enregistrement")
        self.btn_rec.setProperty("class", "Accent")
        self.btn_rec.setIcon(_draw_vec_icon("rec", "#06101c", 12))
        self._restyle(self.btn_rec)
        self.btn_read_dtc.setEnabled(True)
        self.btn_scan_pids.setEnabled(True)
        tag = "Simulation" if self.active_client.simulated else ("J2534 connecté" if self.active_client is self.j2534_client else "ELM327 connecté")
        self._set_pill(tag, "ok")

        snap = self.recorder.snapshot()
        if snap["count"] < 2:
            self._set_status_text("Enregistrement trop court (< 2 points), aucun fichier créé.")
            return

        dlg = PostSaveDialog(
            self,
            is_cold=(self.recorder.meta.get("type") == "cold_start"),
            detected_cranks=snap["crank_count"],
            count=snap["count"],
            duration_s=snap["duration_s"],
        )
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.result_data:
            self._set_status_text("Enregistrement annulé (non sauvegardé).")
            return

        also_csv = bool(dlg.result_data.pop("also_csv", True))
        try:
            jpath, cpath = self.recorder.save_files(self.out_dir, post_meta=dlg.result_data, also_csv=also_csv)
            body = f"Fichier principal (.e85log.json) :\n{jpath}"
            if cpath:
                body += f"\n\nCopie tableur (.csv) :\n{cpath}"
            body += "\n\nImportez le .e85log.json dans l'onglet « Ajustage & Logs ELM327 » du site E85 Stage 1 Studio."
            self._set_status_text(f"Sauvegardé : {jpath}")
            self._msg("Log enregistré avec succès", body, "ok")
        except Exception as exc:
            self._msg("Erreur d'enregistrement", str(exc), "err")

    def _mark(self, kind: str, label: str) -> None:
        self.recorder.add_event(kind, label)
        self._set_status_text(f"Marqueur ajouté : {label}")

    def _choose_log_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choisir le dossier de sauvegarde des logs", self.out_dir)
        if d:
            self.out_dir = d
            self._set_status_text(f"Dossier de sortie : {self.out_dir}")

    def _open_log_dir(self) -> None:
        os.makedirs(self.out_dir, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(self.out_dir)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", self.out_dir])

    def _ui_tick(self) -> None:
        if not (self.recorder.recording or self.recorder.samples):
            return
        snap = self.recorder.snapshot()
        lat = snap["latest"]
        fmt = lambda k, d=1, suf="": f"{lat[k]:.{d}f}{suf}" if isinstance(lat.get(k), (int, float)) else "—"
        self._kpi_vals["rpm"].setText(f"{round(lat['rpm'])}" if isinstance(lat.get("rpm"), (int, float)) else "—")
        self._kpi_vals["vbat_v"].setText(fmt("vbat_v", 2, " V"))
        self._kpi_vals["clt_c"].setText(fmt("clt_c", 1, " °C"))
        self._kpi_vals["iat_c"].setText(fmt("iat_c", 1, " °C"))
        self._kpi_vals["stft_pct"].setText(f"{lat['stft_pct']:+.1f} %" if isinstance(lat.get("stft_pct"), (int, float)) else "—")
        self._kpi_vals["ltft_pct"].setText(f"{lat['ltft_pct']:+.1f} %" if isinstance(lat.get("ltft_pct"), (int, float)) else "—")
        self._kpi_vals["spark_deg"].setText(fmt("spark_deg", 1, "°"))
        if isinstance(lat.get("lambda_eq"), (int, float)):
            self._kpi_vals["lambda_o2"].setText(f"{lat['lambda_eq']:.3f} λ")
        elif isinstance(lat.get("o2_v"), (int, float)):
            self._kpi_vals["lambda_o2"].setText(f"{lat['o2_v']:.2f} V")
        else:
            self._kpi_vals["lambda_o2"].setText("—")
        self._kpi_vals["load_pct"].setText(fmt("load_pct", 1, " %"))
        if isinstance(lat.get("rail_kpa"), (int, float)):
            self._kpi_vals["map_rail"].setText(f"{lat['rail_kpa'] / 1000.0:.1f} MPa")
        elif isinstance(lat.get("map_kpa"), (int, float)):
            self._kpi_vals["map_rail"].setText(f"{lat['map_kpa']:.0f} kPa")
        else:
            self._kpi_vals["map_rail"].setText("—")
        self._kpi_vals["hz"].setText(f"{snap['hz']:.1f} Hz")
        self._kpi_vals["dur"].setText(f"{snap['duration_s']:.0f}s · {snap['count']}")
        self.chart.set_data(snap["tail"], list(self.recorder.events))

    def closeEvent(self, event: Any) -> None:
        if self.recorder.recording:
            ok = self._msg(
                "Enregistrement actif",
                "Un enregistrement est en cours. Quitter sans sauvegarder ?",
                tone="warn",
                confirm=True,
            )
            if not ok:
                event.ignore()
                return
            self.recorder.stop()
        self.elm_client.disconnect(wait=False)
        self.j2534_client.disconnect()
        event.accept()


def main() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("E85Stage1Studio.OBDLogger.2")
        except Exception:
            pass
    app = QApplication(sys.argv)
    app.setApplicationName("E85 OBD Logger")
    app.setWindowIcon(_build_app_icon())
    chev_url = _asset_path("assets", "chevron.png").replace("\\", "/")
    app.setStyleSheet(QSS.replace("__CHEVRON__", chev_url))
    win = LoggerWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
