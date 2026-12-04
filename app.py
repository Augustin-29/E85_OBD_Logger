"""E85 OBD Logger — Application Windows (ELM327 USB / Bluetooth COM / Wi-Fi + Simulateur).

Interface sombre sobre coherente avec E85 Stage 1 Studio.
Exporte des logs legers au format `e85_obd_log_v1` (.e85log.json) et .csv
directement importables dans l'onglet « Ajustage & Logs ELM327 » du site web.
"""

import ctypes
import os
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

from elm327 import Elm327Client, HAS_SERIAL, list_serial_ports
from logger_core import APP_VERSION, SessionRecorder

# Palette sombre coherente avec E85_Web_Studio
BG = "#0b0f16"
BG2 = "#111824"
CARD = "#151e2d"
BORDER = "#25334a"
TEXT = "#eef2f7"
MUTED = "#93a4bc"
ACCENT = "#10b981"
INFO = "#38bdf8"
WARN = "#f59e0b"
ERR = "#ef4444"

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


def _default_log_dir() -> str:
    docs = os.path.join(os.path.expanduser("~"), "Documents")
    base = docs if os.path.isdir(docs) else os.path.expanduser("~")
    return os.path.join(base, "E85_OBD_Logs")


def _enable_hidpi() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def _parse_opt_float(text: str) -> Optional[float]:
    s = (text or "").strip().replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


class PostSaveDialog(tk.Toplevel):
    """Petite fenetre de validation apres arret (coups de cle, ressenti, note)."""

    def __init__(self, parent: tk.Tk, is_cold: bool, detected_cranks: int, default_notes: str = "") -> None:
        super().__init__(parent)
        self.title("Finaliser et sauvegarder le log")
        self.configure(bg=BG2)
        self.resizable(False, False)
        self.transient(parent)
        self.grab_set()
        self.result: Optional[Dict[str, Any]] = None

        frm = tk.Frame(self, bg=BG2, padx=18, pady=16)
        frm.pack(fill="both", expand=True)

        tk.Label(
            frm, text="Résumé de l'essai avant enregistrement",
            bg=BG2, fg=TEXT, font=("Segoe UI", 12, "bold"),
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))

        self.var_cranks = tk.StringVar(value=str(max(1, detected_cranks)) if detected_cranks > 0 else "1")
        self.var_feeling = tk.StringVar(value=START_FEELINGS[0][0])
        self.var_csv = tk.BooleanVar(value=True)

        row_i = 1
        if is_cold:
            tk.Label(frm, text="Nombre de coups de clé :", bg=BG2, fg=MUTED, font=("Segoe UI", 10)).grid(
                row=row_i, column=0, sticky="w", pady=4, padx=(0, 10)
            )
            cb_c = ttk.Combobox(frm, textvariable=self.var_cranks, values=["1", "2", "3", "4", "5"], state="readonly", width=12)
            cb_c.grid(row=row_i, column=1, sticky="w", pady=4)
            row_i += 1

            tk.Label(frm, text="Ressenti au démarrage :", bg=BG2, fg=MUTED, font=("Segoe UI", 10)).grid(
                row=row_i, column=0, sticky="w", pady=4, padx=(0, 10)
            )
            cb_f = ttk.Combobox(frm, textvariable=self.var_feeling, values=[lbl for lbl, _ in START_FEELINGS], state="readonly", width=28)
            cb_f.grid(row=row_i, column=1, sticky="w", pady=4)
            row_i += 1

        tk.Label(frm, text="Note / observation (facultatif) :", bg=BG2, fg=MUTED, font=("Segoe UI", 10)).grid(
            row=row_i, column=0, columnspan=2, sticky="w", pady=(8, 3)
        )
        row_i += 1

        self.txt_notes = tk.Text(
            frm, width=48, height=4, bg=CARD, fg=TEXT, insertbackground=TEXT,
            relief="solid", bd=1, font=("Segoe UI", 10), wrap="word",
        )
        self.txt_notes.grid(row=row_i, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        if default_notes:
            self.txt_notes.insert("1.0", default_notes)
        row_i += 1

        chk = tk.Checkbutton(
            frm, text="Exporter aussi une copie .csv (en plus du .e85log.json)",
            variable=self.var_csv, bg=BG2, fg=TEXT, selectcolor=CARD,
            activebackground=BG2, activeforeground=TEXT, font=("Segoe UI", 9),
        )
        chk.grid(row=row_i, column=0, columnspan=2, sticky="w", pady=(0, 12))
        row_i += 1

        btns = tk.Frame(frm, bg=BG2)
        btns.grid(row=row_i, column=0, columnspan=2, sticky="e")
        tk.Button(
            btns, text="Annuler (ne pas sauver)", command=self._cancel,
            bg=CARD, fg=MUTED, relief="flat", padx=10, pady=6, cursor="hand2",
        ).pack(side="left", padx=(0, 8))
        tk.Button(
            btns, text="Enregistrer le log", command=lambda: self._ok(is_cold),
            bg=ACCENT, fg="#06101c", font=("Segoe UI", 10, "bold"),
            relief="flat", padx=14, pady=6, cursor="hand2",
        ).pack(side="left")

        self.bind("<Escape>", lambda _e: self._cancel())
        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(40, px)}+{max(40, py)}")

    def _cancel(self) -> None:
        self.result = None
        self.destroy()

    def _ok(self, is_cold: bool) -> None:
        feel_map = dict(START_FEELINGS)
        self.result = {
            "crank_attempts": int(self.var_cranks.get()) if is_cold else None,
            "start_feeling": feel_map.get(self.var_feeling.get(), "") if is_cold else "",
            "notes": self.txt_notes.get("1.0", "end").strip()[:500],
            "also_csv": bool(self.var_csv.get()),
        }
        self.destroy()


class LoggerApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"E85 OBD Logger v{APP_VERSION} — Enregistreur ELM327")
        self.geometry("1040x710")
        self.minsize(900, 620)
        self.configure(bg=BG)

        self.client = Elm327Client()
        self.recorder = SessionRecorder(self.client)
        self.out_dir = _default_log_dir()
        self._port_map: Dict[str, str] = {}
        self._chart_mode = tk.StringVar(value="rpm")

        self._setup_styles()
        self._build_ui()
        self._refresh_ports()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, self._ui_tick)

    def _setup_styles(self) -> None:
        st = ttk.Style(self)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("TCombobox", fieldbackground=CARD, background=CARD, foreground=TEXT, bordercolor=BORDER, arrowcolor=TEXT)
        st.map("TCombobox", fieldbackground=[("readonly", CARD)], foreground=[("readonly", TEXT)])

    def _build_ui(self) -> None:
        # ---- Topbar ----
        top = tk.Frame(self, bg=BG2, padx=16, pady=10, highlightthickness=1, highlightbackground=BORDER)
        top.pack(fill="x")

        logo = tk.Label(top, text="E85", bg=ACCENT, fg="#06101c", font=("Segoe UI", 11, "bold"), width=4, pady=4)
        logo.pack(side="left", padx=(0, 10))

        tbox = tk.Frame(top, bg=BG2)
        tbox.pack(side="left")
        tk.Label(tbox, text=f"E85 OBD Logger  v{APP_VERSION}", bg=BG2, fg=TEXT, font=("Segoe UI", 12, "bold")).pack(anchor="w")
        tk.Label(
            tbox, text="Enregistrement ELM327 léger pour l'onglet « Ajustage » de E85 Stage 1 Studio (aucun VIN lu)",
            bg=BG2, fg=MUTED, font=("Segoe UI", 9),
        ).pack(anchor="w")

        self.lbl_conn_pill = tk.Label(
            top, text="Déconnecté", bg=CARD, fg=MUTED, font=("Segoe UI", 9, "bold"),
            padx=10, pady=4, highlightthickness=1, highlightbackground=BORDER,
        )
        self.lbl_conn_pill.pack(side="right")

        # ---- Main body ----
        body = tk.Frame(self, bg=BG, padx=16, pady=12)
        body.pack(fill="both", expand=True)

        # 1. Connexion ELM327
        conn_card = tk.Frame(body, bg=BG2, padx=14, pady=10, highlightthickness=1, highlightbackground=BORDER)
        conn_card.pack(fill="x", pady=(0, 10))

        tk.Label(conn_card, text="1. Adaptateur ELM327", bg=BG2, fg=INFO, font=("Segoe UI", 10, "bold")).grid(
            row=0, column=0, columnspan=8, sticky="w", pady=(0, 6)
        )

        self.var_conn_mode = tk.StringVar(value="serial")
        modes_fr = tk.Frame(conn_card, bg=BG2)
        modes_fr.grid(row=1, column=0, sticky="w", padx=(0, 12))
        for txt, val in (("USB / Bluetooth (COM)", "serial"), ("Wi-Fi (TCP)", "wifi"), ("Simulation (Démo)", "sim")):
            tk.Radiobutton(
                modes_fr, text=txt, value=val, variable=self.var_conn_mode,
                command=self._sync_conn_fields, bg=BG2, fg=TEXT, selectcolor=CARD,
                activebackground=BG2, activeforeground=TEXT, font=("Segoe UI", 9),
            ).pack(side="left", padx=(0, 8))

        self.var_port = tk.StringVar()
        self.cb_port = ttk.Combobox(conn_card, textvariable=self.var_port, state="readonly", width=32)
        self.cb_port.grid(row=1, column=1, padx=(0, 6))

        self.btn_refresh_ports = tk.Button(
            conn_card, text="Actualiser", command=self._refresh_ports,
            bg=CARD, fg=TEXT, relief="flat", padx=8, pady=4, cursor="hand2", font=("Segoe UI", 9),
        )
        self.btn_refresh_ports.grid(row=1, column=2, padx=(0, 8))

        self.var_baud = tk.StringVar(value="Auto")
        self.cb_baud = ttk.Combobox(conn_card, textvariable=self.var_baud, values=["Auto", "38400", "115200", "9600"], state="readonly", width=8)
        self.cb_baud.grid(row=1, column=3, padx=(0, 10))

        self.var_wifi_host = tk.StringVar(value="192.168.0.10")
        self.var_wifi_port = tk.StringVar(value="35000")
        self.wifi_frame = tk.Frame(conn_card, bg=BG2)
        tk.Label(self.wifi_frame, text="IP :", bg=BG2, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        tk.Entry(self.wifi_frame, textvariable=self.var_wifi_host, width=14, bg=CARD, fg=TEXT, insertbackground=TEXT, relief="solid", bd=1).pack(side="left", padx=(3, 8))
        tk.Label(self.wifi_frame, text="Port :", bg=BG2, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
        tk.Entry(self.wifi_frame, textvariable=self.var_wifi_port, width=7, bg=CARD, fg=TEXT, insertbackground=TEXT, relief="solid", bd=1).pack(side="left", padx=(3, 0))

        self.btn_connect = tk.Button(
            conn_card, text="Connecter", command=self._toggle_connect,
            bg=ACCENT, fg="#06101c", font=("Segoe UI", 10, "bold"),
            relief="flat", padx=14, pady=5, cursor="hand2",
        )
        self.btn_connect.grid(row=1, column=5, padx=(6, 0))

        self.btn_read_dtc = tk.Button(
            conn_card, text="Lire DTC", command=self._read_dtcs_now, state="disabled",
            bg=CARD, fg=TEXT, relief="flat", padx=10, pady=5, cursor="hand2", font=("Segoe UI", 9),
        )
        self.btn_read_dtc.grid(row=1, column=6, padx=(6, 0))

        self.lbl_proto = tk.Label(conn_card, text="Mettez le contact (moteur coupé) avant de cliquer sur Connecter.", bg=BG2, fg=MUTED, font=("Segoe UI", 9))
        self.lbl_proto.grid(row=2, column=0, columnspan=8, sticky="w", pady=(6, 0))

        # 2. Parametres de session (special demarrage a froid)
        cfg_card = tk.Frame(body, bg=BG2, padx=14, pady=10, highlightthickness=1, highlightbackground=BORDER)
        cfg_card.pack(fill="x", pady=(0, 10))

        tk.Label(cfg_card, text="2. Contexte de l'essai (à renseigner avant de tourner la clé)", bg=BG2, fg=INFO, font=("Segoe UI", 10, "bold")).grid(
            row=0, column=0, columnspan=6, sticky="w", pady=(0, 6)
        )

        self.var_stype = tk.StringVar(value=SESSION_TYPES[0][0])
        self.var_amb = tk.StringVar(value="")
        self.var_soak = tk.StringVar(value="")
        self.var_engine = tk.StringVar(value="TU5JP4")
        self.var_fuel = tk.StringVar(value=FUEL_TYPES[0][0])
        self.var_vehicle = tk.StringVar(value="")

        def _lbl(r: int, c: int, txt: str) -> None:
            tk.Label(cfg_card, text=txt, bg=BG2, fg=MUTED, font=("Segoe UI", 9)).grid(row=r, column=c, sticky="w", padx=(0, 10))

        _lbl(1, 0, "Type d'essai")
        _lbl(1, 1, "Temp. extérieure (°C)")
        _lbl(1, 2, "Arrêt depuis (heures)")
        _lbl(1, 3, "Code moteur")
        _lbl(1, 4, "Carburant")
        _lbl(1, 5, "Véhicule (facultatif)")

        ttk.Combobox(cfg_card, textvariable=self.var_stype, values=[x[0] for x in SESSION_TYPES], state="readonly", width=27).grid(row=2, column=0, sticky="ew", padx=(0, 10), pady=(2, 0))
        tk.Entry(cfg_card, textvariable=self.var_amb, width=12, bg=CARD, fg=TEXT, insertbackground=TEXT, relief="solid", bd=1, font=("Consolas", 10)).grid(row=2, column=1, sticky="ew", padx=(0, 10), pady=(2, 0))
        tk.Entry(cfg_card, textvariable=self.var_soak, width=10, bg=CARD, fg=TEXT, insertbackground=TEXT, relief="solid", bd=1, font=("Consolas", 10)).grid(row=2, column=2, sticky="ew", padx=(0, 10), pady=(2, 0))
        ttk.Combobox(cfg_card, textvariable=self.var_engine, values=ENGINE_CODES, state="readonly", width=10).grid(row=2, column=3, sticky="ew", padx=(0, 10), pady=(2, 0))
        ttk.Combobox(cfg_card, textvariable=self.var_fuel, values=[x[0] for x in FUEL_TYPES], state="readonly", width=20).grid(row=2, column=4, sticky="ew", padx=(0, 10), pady=(2, 0))
        tk.Entry(cfg_card, textvariable=self.var_vehicle, width=22, bg=CARD, fg=TEXT, insertbackground=TEXT, relief="solid", bd=1).grid(row=2, column=5, sticky="ew", pady=(2, 0))
        cfg_card.grid_columnconfigure(5, weight=1)

        # Tip froid
        tip = tk.Label(
            cfg_card,
            text="Procédure démarrage à froid : Contact ON (moteur coupé) → Connecter → Saisir T° ext → Démarrer l'enregistrement → Attendre 2 s → Tourner la clé → Laisser tourner 60–90 s → Arrêter et sauvegarder.",
            bg=BG2, fg="#fde68a", font=("Segoe UI", 9), anchor="w",
        )
        tip.grid(row=3, column=0, columnspan=6, sticky="w", pady=(7, 0))

        # 3. Barre d'actions d'enregistrement
        act = tk.Frame(body, bg=BG2, padx=14, pady=10, highlightthickness=1, highlightbackground=BORDER)
        act.pack(fill="x", pady=(0, 10))

        self.btn_rec = tk.Button(
            act, text="Démarrer l'enregistrement", command=self._toggle_record, state="disabled",
            bg=ACCENT, fg="#06101c", font=("Segoe UI", 10, "bold"),
            relief="flat", padx=16, pady=7, cursor="hand2",
        )
        self.btn_rec.pack(side="left", padx=(0, 10))

        self.btn_mk_crank = tk.Button(
            act, text="Marquer coup de clé", command=lambda: self._mark("crank_manual", "Coup de clé (manuel)"),
            state="disabled", bg=CARD, fg=TEXT, relief="flat", padx=10, pady=6, cursor="hand2", font=("Segoe UI", 9),
        )
        self.btn_mk_crank.pack(side="left", padx=(0, 6))

        self.btn_mk_mis = tk.Button(
            act, text="Marquer raté / broutage", command=lambda: self._mark("misfire_felt", "Raté / broutage ressenti"),
            state="disabled", bg=CARD, fg=TEXT, relief="flat", padx=10, pady=6, cursor="hand2", font=("Segoe UI", 9),
        )
        self.btn_mk_mis.pack(side="left", padx=(0, 6))

        self.btn_mk_wot = tk.Button(
            act, text="Marquer pleine charge", command=lambda: self._mark("wot_mark", "Pleine charge (WOT)"),
            state="disabled", bg=CARD, fg=TEXT, relief="flat", padx=10, pady=6, cursor="hand2", font=("Segoe UI", 9),
        )
        self.btn_mk_wot.pack(side="left")

        tk.Button(
            act, text="Dossier logs", command=self._open_log_dir,
            bg=CARD, fg=MUTED, relief="flat", padx=9, pady=6, cursor="hand2", font=("Segoe UI", 9),
        ).pack(side="right")
        tk.Button(
            act, text="Changer dossier", command=self._choose_log_dir,
            bg=CARD, fg=MUTED, relief="flat", padx=9, pady=6, cursor="hand2", font=("Segoe UI", 9),
        ).pack(side="right", padx=(0, 6))

        # 4. Grille KPI temps reel
        kpi_wrap = tk.Frame(body, bg=BG)
        kpi_wrap.pack(fill="x", pady=(0, 10))
        specs = [
            ("rpm", "Régime", "tr/min", ACCENT),
            ("vbat_v", "Batterie", "V", INFO),
            ("clt_c", "Temp. eau", "°C", WARN),
            ("iat_c", "Temp. air", "°C", TEXT),
            ("stft_pct", "STFT", "%", WARN),
            ("ltft_pct", "LTFT", "%", INFO),
            ("spark_deg", "Avance", "°", "#a78bfa"),
            ("lambda_o2", "Lambda / O2", "", ACCENT),
            ("load_pct", "Charge", "%", TEXT),
            ("map_rail", "MAP / Rail", "", TEXT),
            ("hz", "Cadence", "Hz", MUTED),
            ("dur", "Durée / Pts", "", MUTED),
        ]
        self.kpi_labels: Dict[str, tk.Label] = {}
        for idx, (key, title, unit, col) in enumerate(specs):
            r, c = divmod(idx, 6)
            tile = tk.Frame(kpi_wrap, bg=CARD, padx=10, pady=7, highlightthickness=1, highlightbackground=BORDER)
            tile.grid(row=r, column=c, sticky="ew", padx=3, pady=3)
            tk.Label(tile, text=title, bg=CARD, fg=MUTED, font=("Segoe UI", 8)).pack(anchor="w")
            lbl = tk.Label(tile, text="—", bg=CARD, fg=col, font=("Consolas", 13, "bold"))
            lbl.pack(anchor="w", pady=(1, 0))
            self.kpi_labels[key] = lbl
            kpi_wrap.grid_columnconfigure(c, weight=1)

        # 5. Graphique temps reel
        chart_card = tk.Frame(body, bg=BG2, padx=12, pady=10, highlightthickness=1, highlightbackground=BORDER)
        chart_card.pack(fill="both", expand=True)

        ch_head = tk.Frame(chart_card, bg=BG2)
        ch_head.pack(fill="x", pady=(0, 6))
        tk.Label(ch_head, text="Courbe temps réel (derniers 140 points)", bg=BG2, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(side="left")

        for lbl, val in (("Régime (RPM)", "rpm"), ("Batterie (V)", "vbat_v"), ("Trims (%)", "trims"), ("Avance (°)", "spark_deg"), ("Eau (°C)", "clt_c")):
            tk.Radiobutton(
                ch_head, text=lbl, value=val, variable=self._chart_mode,
                bg=BG2, fg=MUTED, selectcolor=CARD, indicatoron=False,
                padx=8, pady=2, relief="flat", cursor="hand2", font=("Segoe UI", 9),
            ).pack(side="right", padx=2)

        self.canvas = tk.Canvas(chart_card, bg="#0c1320", highlightthickness=1, highlightbackground=BORDER, height=180)
        self.canvas.pack(fill="both", expand=True)

        # Status bar
        self.lbl_status = tk.Label(
            self, text=f"Dossier de sortie : {self.out_dir}", bg=BG2, fg=MUTED,
            anchor="w", padx=14, pady=5, font=("Segoe UI", 9),
            highlightthickness=1, highlightbackground=BORDER,
        )
        self.lbl_status.pack(fill="x", side="bottom")

        self._sync_conn_fields()

    def _sync_conn_fields(self) -> None:
        m = self.var_conn_mode.get()
        if m == "serial":
            self.wifi_frame.grid_forget()
            self.cb_port.grid(row=1, column=1, padx=(0, 6))
            self.btn_refresh_ports.grid(row=1, column=2, padx=(0, 8))
            self.cb_baud.grid(row=1, column=3, padx=(0, 10))
        elif m == "wifi":
            self.cb_port.grid_forget()
            self.btn_refresh_ports.grid_forget()
            self.cb_baud.grid_forget()
            self.wifi_frame.grid(row=1, column=1, columnspan=3, sticky="w", padx=(0, 10))
        else:
            self.cb_port.grid_forget()
            self.btn_refresh_ports.grid_forget()
            self.cb_baud.grid_forget()
            self.wifi_frame.grid_forget()

    def _refresh_ports(self) -> None:
        ports = list_serial_ports()
        self._port_map = {lbl: dev for dev, lbl in ports}
        labels = [lbl for _, lbl in ports]
        self.cb_port["values"] = labels
        if labels:
            self.var_port.set(labels[0])
        else:
            self.var_port.set("Aucun port COM détecté" if HAS_SERIAL else "pyserial manquant")

    def _set_status(self, msg: str) -> None:
        self.after(0, lambda: self.lbl_status.config(text=msg))

    def _toggle_connect(self) -> None:
        if self.recorder.recording:
            messagebox.showwarning("Enregistrement actif", "Arrêtez l'enregistrement avant de déconnecter l'adaptateur.")
            return
        if self.client.connected:
            self.client.disconnect()
            self.btn_connect.config(text="Connecter", bg=ACCENT, fg="#06101c")
            self.btn_rec.config(state="disabled")
            self.btn_read_dtc.config(state="disabled")
            self.lbl_conn_pill.config(text="Déconnecté", fg=MUTED)
            self.lbl_proto.config(text="Adaptateur déconnecté.")
            self._set_status("Déconnecté.")
            return

        mode = self.var_conn_mode.get()
        self.btn_connect.config(state="disabled", text="Connexion…")
        self.lbl_conn_pill.config(text="Connexion…", fg=WARN)

        def _worker() -> None:
            try:
                if mode == "sim":
                    amb = _parse_opt_float(self.var_amb.get())
                    self.client.connect_simulator(ambient_temp_c=amb if amb is not None else 3.5)
                elif mode == "wifi":
                    host = self.var_wifi_host.get().strip() or "192.168.0.10"
                    port = int(self.var_wifi_port.get().strip() or "35000")
                    self.client.connect_wifi(host, port)
                else:
                    dev = self._port_map.get(self.var_port.get(), "")
                    if not dev:
                        raise RuntimeError("Sélectionnez un port COM valide (ou choisissez le mode Simulation pour tester).")
                    b_raw = self.var_baud.get()
                    baud = 0 if b_raw == "Auto" else int(b_raw)
                    self.client.connect_serial(dev, baudrate=baud)
                self.after(0, self._on_connected)
            except Exception as exc:
                self.after(0, lambda e=exc: self._on_connect_err(str(e)))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_connected(self) -> None:
        self.btn_connect.config(state="normal", text="Déconnecter", bg=CARD, fg=TEXT)
        self.btn_rec.config(state="normal")
        self.btn_read_dtc.config(state="normal")
        self.lbl_conn_pill.config(text="Simulation active" if self.client.simulated else "ELM327 connecté", fg=ACCENT)
        self.lbl_proto.config(
            text=f"{self.client.adapter_id}  ·  Protocole : {self.client.protocol}  ·  {len(self.client.supported_pids)} PIDs E85 actifs"
        )
        self._set_status("Prêt à enregistrer.")

    def _on_connect_err(self, msg: str) -> None:
        self.btn_connect.config(state="normal", text="Connecter", bg=ACCENT, fg="#06101c")
        self.lbl_conn_pill.config(text="Erreur connexion", fg=ERR)
        self._set_status(f"Échec connexion : {msg}")
        messagebox.showerror("Connexion ELM327 impossible", msg)

    def _read_dtcs_now(self) -> None:
        if not self.client.connected or self.recorder.recording:
            return
        self._set_status("Lecture des codes défauts (Mode 03 / Mode 07)…")

        def _w() -> None:
            try:
                stored, pending = self.client.read_dtcs()
                txt = (
                    f"DTC stockés (Mode 03) : {', '.join(stored) if stored else 'Aucun'}\n"
                    f"DTC en attente (Mode 07) : {', '.join(pending) if pending else 'Aucun'}"
                )
                self.after(0, lambda: messagebox.showinfo("Codes défauts OBD-II", txt))
                self._set_status("Lecture DTC terminée.")
            except Exception as exc:
                self.after(0, lambda e=exc: messagebox.showerror("Erreur lecture DTC", str(e)))

        threading.Thread(target=_w, daemon=True).start()

    def _toggle_record(self) -> None:
        if not self.recorder.recording:
            amb_raw = self.var_amb.get().strip()
            amb = _parse_opt_float(amb_raw)
            if amb_raw and amb is None:
                messagebox.showwarning("Température invalide", "Saisissez un nombre valide pour la température extérieure (ex : 3.5).")
                return
            stype = dict(SESSION_TYPES).get(self.var_stype.get(), "cold_start")
            if stype == "cold_start" and amb is None:
                ok = messagebox.askyesno(
                    "Température extérieure non saisie",
                    "La température extérieure aide beaucoup à ajuster le démarrage à froid.\nContinuer quand même sans la renseigner ?",
                )
                if not ok:
                    return
            soak = _parse_opt_float(self.var_soak.get())
            meta = {
                "type": stype,
                "ambient_temp_c": amb,
                "soak_hours": soak,
                "fuel_type": dict(FUEL_TYPES).get(self.var_fuel.get(), "E85_winter"),
                "engine_code": self.var_engine.get(),
                "vehicle": self.var_vehicle.get().strip()[:120],
            }
            self.btn_rec.config(state="disabled", text="Initialisation…")
            self.btn_read_dtc.config(state="disabled")

            def _start_w() -> None:
                try:
                    self.recorder.start(meta, on_status=self._set_status)
                    self.after(0, self._on_rec_started)
                except Exception as exc:
                    self.after(0, lambda e=exc: (
                        self.btn_rec.config(state="normal", text="Démarrer l'enregistrement", bg=ACCENT, fg="#06101c"),
                        messagebox.showerror("Erreur démarrage", str(e)),
                    ))

            threading.Thread(target=_start_w, daemon=True).start()
        else:
            self.btn_rec.config(state="disabled", text="Finalisation…")
            for b in (self.btn_mk_crank, self.btn_mk_mis, self.btn_mk_wot):
                b.config(state="disabled")

            def _stop_w() -> None:
                self.recorder.stop(on_status=self._set_status)
                self.after(0, self._on_rec_stopped)

            threading.Thread(target=_stop_w, daemon=True).start()

    def _on_rec_started(self) -> None:
        self.btn_rec.config(state="normal", text="Arrêter et sauvegarder", bg=ERR, fg="#ffffff")
        for b in (self.btn_mk_crank, self.btn_mk_mis, self.btn_mk_wot):
            b.config(state="normal")
        self.lbl_conn_pill.config(text="ENREGISTREMENT", fg=ERR)

    def _on_rec_stopped(self) -> None:
        self.btn_rec.config(state="normal", text="Démarrer l'enregistrement", bg=ACCENT, fg="#06101c")
        self.btn_read_dtc.config(state="normal")
        self.lbl_conn_pill.config(text="Simulation active" if self.client.simulated else "ELM327 connecté", fg=ACCENT)

        snap = self.recorder.snapshot()
        if snap["count"] < 2:
            self._set_status("Enregistrement trop court (< 2 échantillons), aucun fichier créé.")
            return

        is_cold = (self.recorder.meta.get("type") == "cold_start")
        dlg = PostSaveDialog(self, is_cold=is_cold, detected_cranks=snap["crank_count"])
        self.wait_window(dlg)
        if dlg.result is None:
            self._set_status("Enregistrement annulé (non sauvegardé).")
            return

        also_csv = bool(dlg.result.pop("also_csv", True))
        try:
            jpath, cpath = self.recorder.save_files(self.out_dir, post_meta=dlg.result, also_csv=also_csv)
            msg = f"Log sauvegardé ({snap['count']} points, {snap['duration_s']:.1f} s) :\n{jpath}"
            if cpath:
                msg += f"\n\nCopie CSV :\n{cpath}"
            msg += "\n\nVous pouvez importer le fichier .e85log.json directement dans l'onglet « Ajustage & Logs ELM327 » du site web."
            self._set_status(f"Enregistré : {os.path.basename(jpath)}")
            messagebox.showinfo("Log enregistré", msg)
        except Exception as exc:
            messagebox.showerror("Erreur d'enregistrement", str(exc))

    def _mark(self, kind: str, label: str) -> None:
        self.recorder.add_event(kind, label)
        self._set_status(f"Marqueur ajouté : {label}")

    def _choose_log_dir(self) -> None:
        d = filedialog.askdirectory(initialdir=self.out_dir, title="Choisir le dossier de sauvegarde des logs")
        if d:
            self.out_dir = d
            self._set_status(f"Dossier de sortie : {self.out_dir}")

    def _open_log_dir(self) -> None:
        os.makedirs(self.out_dir, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(self.out_dir)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", self.out_dir])

    def _ui_tick(self) -> None:
        if self.recorder.recording or self.recorder.samples:
            snap = self.recorder.snapshot()
            lat = snap["latest"]
            fmt = lambda k, d=1, suf="": f"{lat[k]:.{d}f}{suf}" if isinstance(lat.get(k), (int, float)) else "—"
            self.kpi_labels["rpm"].config(text=f"{round(lat['rpm'])}" if isinstance(lat.get("rpm"), (int, float)) else "—")
            self.kpi_labels["vbat_v"].config(text=fmt("vbat_v", 2, " V"))
            self.kpi_labels["clt_c"].config(text=fmt("clt_c", 1, " °C"))
            self.kpi_labels["iat_c"].config(text=fmt("iat_c", 1, " °C"))
            self.kpi_labels["stft_pct"].config(text=f"{lat['stft_pct']:+.1f} %" if isinstance(lat.get("stft_pct"), (int, float)) else "—")
            self.kpi_labels["ltft_pct"].config(text=f"{lat['ltft_pct']:+.1f} %" if isinstance(lat.get("ltft_pct"), (int, float)) else "—")
            self.kpi_labels["spark_deg"].config(text=fmt("spark_deg", 1, "°"))
            if isinstance(lat.get("lambda_eq"), (int, float)):
                self.kpi_labels["lambda_o2"].config(text=f"{lat['lambda_eq']:.3f} λ")
            elif isinstance(lat.get("o2_v"), (int, float)):
                self.kpi_labels["lambda_o2"].config(text=f"{lat['o2_v']:.2f} V")
            else:
                self.kpi_labels["lambda_o2"].config(text="—")
            self.kpi_labels["load_pct"].config(text=fmt("load_pct", 1, " %"))
            if isinstance(lat.get("rail_kpa"), (int, float)):
                self.kpi_labels["map_rail"].config(text=f"{lat['rail_kpa']/1000.0:.1f} MPa")
            elif isinstance(lat.get("map_kpa"), (int, float)):
                self.kpi_labels["map_rail"].config(text=f"{lat['map_kpa']:.0f} kPa")
            else:
                self.kpi_labels["map_rail"].config(text="—")
            self.kpi_labels["hz"].config(text=f"{snap['hz']:.1f} Hz")
            self.kpi_labels["dur"].config(text=f"{snap['duration_s']:.0f}s · {snap['count']}")
            self._draw_live_chart(snap["tail"])
        self.after(200, self._ui_tick)

    def _draw_live_chart(self, tail: List[Dict[str, Any]]) -> None:
        c = self.canvas
        w = max(300, c.winfo_width())
        h = max(120, c.winfo_height())
        c.delete("all")
        if len(tail) < 2:
            c.create_text(w // 2, h // 2, text="En attente de données…", fill=MUTED, font=("Segoe UI", 10))
            return

        mode = self._chart_mode.get()
        if mode == "trims":
            series = [
                ("LTFT", INFO, [r.get("ltft_pct") for r in tail]),
                ("STFT", WARN, [r.get("stft_pct") for r in tail]),
            ]
            zero_line = True
            dec = 1
        else:
            col_map = {"rpm": ACCENT, "vbat_v": INFO, "spark_deg": "#a78bfa", "clt_c": WARN}
            series = [(mode, col_map.get(mode, ACCENT), [r.get(mode) for r in tail])]
            zero_line = False
            dec = 0 if mode == "rpm" else (2 if mode == "vbat_v" else 1)

        nums = [v for _, _, vs in series for v in vs if isinstance(v, (int, float))]
        if not nums:
            c.create_text(w // 2, h // 2, text="PID non disponible sur cet ECU", fill=MUTED, font=("Segoe UI", 10))
            return

        lo, hi = min(nums), max(nums)
        if zero_line:
            lo, hi = min(lo, 0.0), max(hi, 0.0)
        span = hi - lo
        mg = span * 0.14 if span > 1e-4 else max(1.0, abs(hi) * 0.1)
        lo -= mg
        hi += mg

        pl, pr, pt, pb = 54, 16, 14, 22
        pw, ph = w - pl - pr, h - pt - pb
        n = len(tail)
        x_at = lambda i: pl + (pw * i) / (n - 1)
        y_at = lambda v: pt + ph * (1.0 - (v - lo) / (hi - lo))

        for i in range(5):
            y = pt + (ph * i) / 4.0
            val = hi - ((hi - lo) * i) / 4.0
            c.create_line(pl, y, pl + pw, y, fill="#1c2940")
            c.create_text(pl - 6, y, text=f"{val:.{dec}f}", fill=MUTED, anchor="e", font=("Consolas", 8))

        if zero_line and lo < 0 < hi:
            y0 = y_at(0.0)
            c.create_line(pl, y0, pl + pw, y0, fill="#64748b", dash=(4, 4))

        for _, color, vs in series:
            seg: List[float] = []
            for i, v in enumerate(vs):
                if isinstance(v, (int, float)):
                    seg.extend((x_at(i), y_at(v)))
                else:
                    if len(seg) >= 4:
                        c.create_line(*seg, fill=color, width=2)
                    seg = []
            if len(seg) >= 4:
                c.create_line(*seg, fill=color, width=2)

    def _on_close(self) -> None:
        if self.recorder.recording:
            if not messagebox.askyesno("Quitter", "Un enregistrement est en cours. Quitter sans sauvegarder ?"):
                return
            self.recorder.stop()
        self.client.disconnect()
        self.destroy()


def main() -> None:
    _enable_hidpi()
    app = LoggerApp()
    app.mainloop()


if __name__ == "__main__":
    main()
