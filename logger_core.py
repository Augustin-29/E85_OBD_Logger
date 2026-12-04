"""Thread-safe OBD-II session recorder producing `e85_obd_log_v1` JSON and optional CSV."""

import csv
import datetime
import json
import os
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from elm327 import Elm327Client

APP_VERSION = "1.0.0"
SCHEMA_VERSION = "e85_obd_log_v1"

CSV_COLUMNS = [
    "t_ms", "rpm", "vbat_v", "clt_c", "iat_c", "stft_pct", "ltft_pct",
    "load_pct", "spark_deg", "map_kpa", "tps_pct", "speed_kmh",
    "maf_gs", "lambda_eq", "o2_v", "rail_kpa", "fuel_loop", "amb_obd_c",
]


def _pick_lambda_pid(supported: List[str]) -> Optional[str]:
    for cand in ("0124", "0134", "0144"):
        if cand in supported:
            return cand
    return None


class SessionRecorder:
    """High-priority priority-scheduled polling loop around `Elm327Client`."""

    def __init__(self, client: Elm327Client) -> None:
        self.client = client
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.recording = False
        self.session_id = ""
        self.started_utc = ""
        self.ended_utc = ""
        self.t0_mono = 0.0
        self.meta: Dict[str, Any] = {}
        self.dtc_start: List[str] = []
        self.dtc_pending_start: List[str] = []
        self.dtc_end: List[str] = []
        self.dtc_pending_end: List[str] = []
        self.misfire_mode06: Dict[str, Any] = {"supported": False, "cylinders": {}}
        self.events: List[Dict[str, Any]] = []
        self.samples: List[Dict[str, Any]] = []
        self.latest: Dict[str, Any] = {}
        self.last_error = ""

        # Auto crank / catch / stall detector state
        self._in_crank = False
        self._caught = False
        self._crank_count = 0

    def start(self, meta: Dict[str, Any], on_status: Optional[Callable[[str], None]] = None) -> None:
        if self.recording:
            return
        if not self.client.connected:
            raise RuntimeError("Adaptateur ELM327 non connecte.")

        if self.client.simulated:
            self.client.reset_sim_clock(meta.get("ambient_temp_c"))

        now_dt = datetime.datetime.now(datetime.timezone.utc)
        uid4 = uuid.uuid4().hex[:4].upper()
        with self._lock:
            self.session_id = f"LOG-{now_dt.strftime('%Y%m%d-%H%M%S')}-{uid4}"
            self.started_utc = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            self.ended_utc = ""
            self.meta = dict(meta)
            self.events = []
            self.samples = []
            self.latest = {}
            self.last_error = ""
            self._in_crank = False
            self._caught = False
            self._crank_count = 0
            self.dtc_start, self.dtc_pending_start = [], []
            self.dtc_end, self.dtc_pending_end = [], []
            self.misfire_mode06 = {"supported": False, "cylinders": {}}

        if on_status:
            on_status("Lecture des codes defauts (Mode 03/07)...")
        try:
            d03, d07 = self.client.read_dtcs()
            with self._lock:
                self.dtc_start = d03
                self.dtc_pending_start = d07
        except Exception:
            pass

        self.t0_mono = time.monotonic()
        self._stop_evt.clear()
        self.recording = True
        self._thread = threading.Thread(target=self._poll_loop, name="obd-poll-loop", daemon=True)
        self._thread.start()
        if on_status:
            on_status("Enregistrement en cours...")

    def add_event(self, kind: str, label: str) -> None:
        if not self.recording:
            return
        t_ms = int(round((time.monotonic() - self.t0_mono) * 1000.0))
        with self._lock:
            self.events.append({"t_ms": max(0, t_ms), "kind": kind, "label": label})

    def stop(self, on_status: Optional[Callable[[str], None]] = None) -> None:
        if not self.recording:
            return
        self._stop_evt.set()
        if self._thread is not None:
            self._thread.join(timeout=3.5)
            self._thread = None
        self.recording = False
        self.ended_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        if self.client.connected:
            if on_status:
                on_status("Lecture finale DTC et rates Mode 06...")
            try:
                d03, d07 = self.client.read_dtcs()
                mf = self.client.read_misfires_mode06()
                with self._lock:
                    self.dtc_end = d03
                    self.dtc_pending_end = d07
                    self.misfire_mode06 = mf
            except Exception:
                pass

    def _build_poll_plan(self) -> Tuple[List[str], List[str], List[str], bool]:
        sup = list(self.client.supported_pids)
        stype = (self.meta.get("type") or "cold_start").lower()
        lam_pid = _pick_lambda_pid(sup)
        use_atrv = "0142" not in sup

        if stype == "cold_start":
            fast = [p for p in ("010C", "0142") if p in sup]
            med = [p for p in ("0106", "010E", "010B", "0104", "0114", "0123") if p in sup]
            if lam_pid:
                med.append(lam_pid)
            slow = [p for p in ("0105", "010F", "0107", "0103", "0111", "0146") if p in sup]
        elif stype == "wot":
            fast = [p for p in ("010C", "010E", "0104", "0111") if p in sup]
            if lam_pid:
                fast.append(lam_pid)
            elif "0114" in sup:
                fast.append("0114")
            med = [p for p in ("010B", "0110", "0123", "0106", "010D") if p in sup]
            slow = [p for p in ("0105", "010F", "0107", "0103", "0142") if p in sup]
        else:
            # idle_warmup / cruise / mixed
            fast = [p for p in ("010C", "0106", "0104", "010E") if p in sup]
            med = [p for p in ("010B", "0111", "010D", "0110", "0123", "0114") if p in sup]
            if lam_pid:
                med.append(lam_pid)
            slow = [p for p in ("0105", "010F", "0107", "0103", "0142", "0146") if p in sup]

        if not fast:
            fast = ["010C"]
        return fast, med, slow, use_atrv

    def _poll_loop(self) -> None:
        fast, med, slow, use_atrv = self._build_poll_plan()
        cycle = 0
        med_idx = 0
        slow_cache: Dict[str, Any] = {}
        med_cache: Dict[str, Any] = {}
        is_cold = (self.meta.get("type") or "cold_start").lower() == "cold_start"

        while not self._stop_evt.is_set():
            c_start = time.monotonic()
            row: Dict[str, Any] = {"t_ms": max(0, int(round((c_start - self.t0_mono) * 1000.0)))}
            try:
                if self.client.simulated:
                    # Simulator returns full clean snapshot at ~5 Hz
                    snap = self.client._sim_sample()
                    row.update(snap)
                    time.sleep(0.19)
                else:
                    # 1. Always query fast priority PIDs
                    for pid in fast:
                        if self._stop_evt.is_set():
                            break
                        res = self.client.read_pid(pid)
                        if res:
                            row[res[0]] = res[1]
                    if use_atrv and (is_cold or cycle % 8 == 0):
                        vb = self.client.read_voltage_atrv()
                        if vb is not None:
                            row["vbat_v"] = vb

                    # 2. Rotate 2 medium PIDs per cycle (keeps Hz high on slow KWP ECUs)
                    if med:
                        for _ in range(min(2, len(med))):
                            if self._stop_evt.is_set():
                                break
                            pid = med[med_idx % len(med)]
                            med_idx += 1
                            res = self.client.read_pid(pid)
                            if res:
                                med_cache[res[0]] = res[1]
                                row[res[0]] = res[1]
                        for k, v in med_cache.items():
                            row.setdefault(k, v)

                    # 3. Query all slow PIDs on cycle 0, then 1 slow PID every 4 cycles
                    if slow:
                        if cycle == 0:
                            for pid in slow:
                                if self._stop_evt.is_set():
                                    break
                                res = self.client.read_pid(pid)
                                if res:
                                    slow_cache[res[0]] = res[1]
                                    row[res[0]] = res[1]
                        elif cycle % 4 == 0:
                            pid = slow[(cycle // 4) % len(slow)]
                            res = self.client.read_pid(pid)
                            if res:
                                slow_cache[res[0]] = res[1]
                                row[res[0]] = res[1]
                        for k, v in slow_cache.items():
                            row.setdefault(k, v)

                if len(row) > 1:
                    self._auto_events(row)
                    with self._lock:
                        self.samples.append(row)
                        self.latest = dict(row)
                cycle += 1
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
                time.sleep(0.25)

    def _auto_events(self, row: Dict[str, Any]) -> None:
        rpm = row.get("rpm")
        if not isinstance(rpm, (int, float)):
            return
        t_ms = row["t_ms"]
        if 70 <= rpm <= 550:
            if not self._in_crank:
                self._in_crank = True
                self._crank_count += 1
                with self._lock:
                    self.events.append({
                        "t_ms": t_ms,
                        "kind": "crank_start",
                        "label": f"Demarreur auto #{self._crank_count}",
                    })
        else:
            if self._in_crank:
                self._in_crank = False
            if not self._caught and self._crank_count > 0 and rpm >= 640:
                self._caught = True
                with self._lock:
                    self.events.append({
                        "t_ms": t_ms,
                        "kind": "engine_catch",
                        "label": f"Accroche moteur ({round(rpm)} tr/min)",
                    })
            elif self._caught and rpm < 220:
                self._caught = False
                with self._lock:
                    self.events.append({
                        "t_ms": t_ms,
                        "kind": "stall",
                        "label": "Calage detecte",
                    })

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            n = len(self.samples)
            dur = (self.samples[-1]["t_ms"] - self.samples[0]["t_ms"]) / 1000.0 if n >= 2 else 0.0
            hz = (n - 1) / dur if dur > 0.2 else 0.0
            tail = self.samples[-140:]
            return {
                "recording": self.recording,
                "count": n,
                "duration_s": dur,
                "hz": hz,
                "latest": dict(self.latest),
                "crank_count": self._crank_count,
                "event_count": len(self.events),
                "last_error": self.last_error,
                "tail": tail,
            }

    def build_log_document(self, post_meta: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            m = dict(self.meta)
            if post_meta:
                m.update({k: v for k, v in post_meta.items() if v is not None})
            n = len(self.samples)
            dur = round((self.samples[-1]["t_ms"] - self.samples[0]["t_ms"]) / 1000.0, 2) if n >= 2 else 0.0
            return {
                "schema": SCHEMA_VERSION,
                "app": {
                    "name": "E85 OBD Logger Windows",
                    "version": APP_VERSION,
                    "platform": "windows",
                    "adapter": self.client.adapter_id,
                },
                "session": {
                    "id": self.session_id,
                    "started_at_utc": self.started_utc,
                    "ended_at_utc": self.ended_utc or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "duration_s": dur,
                    "type": m.get("type", "cold_start"),
                    "ambient_temp_c": m.get("ambient_temp_c"),
                    "soak_hours": m.get("soak_hours"),
                    "fuel_type": m.get("fuel_type", "E85_winter"),
                    "engine_code": m.get("engine_code", ""),
                    "vehicle": m.get("vehicle", ""),
                    "crank_attempts": m.get("crank_attempts"),
                    "start_feeling": m.get("start_feeling", ""),
                    "notes": m.get("notes", ""),
                },
                "ecu": {
                    "protocol": self.client.protocol,
                    "supported_pids": list(self.client.supported_pids),
                    "dtc_start": list(self.dtc_start),
                    "dtc_pending_start": list(self.dtc_pending_start),
                    "dtc_end": list(self.dtc_end),
                    "dtc_pending_end": list(self.dtc_pending_end),
                    "misfire_mode06": dict(self.misfire_mode06),
                },
                "events": list(self.events),
                "samples": list(self.samples),
            }

    def save_files(
        self,
        out_dir: str,
        post_meta: Optional[Dict[str, Any]] = None,
        also_csv: bool = True,
    ) -> Tuple[str, Optional[str]]:
        os.makedirs(out_dir, exist_ok=True)
        doc = self.build_log_document(post_meta)
        sess = doc["session"]
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        eng = (sess.get("engine_code") or "ECU").replace(" ", "_")
        stype = (sess.get("type") or "log").replace(" ", "_")
        amb = sess.get("ambient_temp_c")
        amb_tag = f"_{amb:+.0f}C".replace("+", "") if isinstance(amb, (int, float)) else ""
        stem = f"E85_{ts}_{eng}_{stype}{amb_tag}"

        json_path = os.path.join(out_dir, stem + ".e85log.json")
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, separators=(",", ":"))

        csv_path = None
        if also_csv:
            csv_path = os.path.join(out_dir, stem + ".csv")
            with open(csv_path, "w", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, delimiter=";")
                writer.writerow(CSV_COLUMNS)
                for row in doc["samples"]:
                    writer.writerow([row.get(c, "") for c in CSV_COLUMNS])

        return json_path, csv_path
