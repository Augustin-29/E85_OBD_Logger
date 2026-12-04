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

APP_VERSION = "2.2.0"
SCHEMA_VERSION = "e85_obd_log_v1"

CSV_COLUMNS = [
    "t_ms", "rpm", "vbat_v", "clt_c", "iat_c", "stft_pct", "ltft_pct",
    "load_pct", "spark_deg", "map_kpa", "tps_pct", "speed_kmh",
    "maf_gs", "lambda_eq", "o2_v", "rail_kpa", "fuel_loop", "amb_obd_c",
]


def _pick_lambda_pid(supported: List[str]) -> Optional[str]:
    # Bosch MEV17.2 / MED17 (MINI/PSA) expose LSU 4.9 current on 0134 first
    for cand in ("0134", "0124", "0144"):
        if cand in supported:
            return cand
    return None


class SessionRecorder:
    """High-priority priority-scheduled polling loop compatible with `Elm327Client` AND `J2534Client`."""

    def __init__(self, client: Any) -> None:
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
        self._prev_rpm: Optional[float] = None
        self._prev_rpm_t_ms: int = 0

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
            self._prev_rpm = None
            self._prev_rpm_t_ms = 0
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
        # Prefer reading battery via J2534 READ_VBATT / ELM ATRV when 0142 is unavailable
        use_atrv = "0142" not in sup
        has_custom_lambda = bool(getattr(self.client, "lambda_source", "")) and getattr(self.client, "lambda_source", "") not in ("0134", "0124", "0144")
        if getattr(self.client, "lambda_source", "") in ("0134", "0124", "0144"):
            lam_pid = self.client.lambda_source

        if stype == "cold_start":
            fast = [p for p in ("010C", "0142") if p in sup]
            med = [p for p in ("0106", "010E", "010B", "0104", "0114", "0123") if p in sup]
            if lam_pid and not has_custom_lambda:
                med.insert(0, lam_pid)
            slow = [p for p in ("0105", "010F", "0107", "0103", "0111", "0146") if p in sup]
        elif stype == "wot":
            fast = [p for p in ("010C", "010E", "0104", "0111") if p in sup]
            if lam_pid and not has_custom_lambda:
                fast.append(lam_pid)
            elif "0114" in sup and not has_custom_lambda:
                fast.append("0114")
            med = [p for p in ("010B", "0110", "0123", "0106", "010D") if p in sup]
            slow = [p for p in ("0105", "010F", "0107", "0103", "0142") if p in sup]
        else:
            # idle_warmup / cruise / mixed
            fast = [p for p in ("010C", "0106", "0104", "010E") if p in sup]
            med = [p for p in ("010B", "0111", "010D", "0110", "0123", "0114") if p in sup]
            if lam_pid and not has_custom_lambda:
                med.insert(0, lam_pid)
            slow = [p for p in ("0105", "010F", "0107", "0103", "0142", "0146") if p in sup]

        if not fast and not getattr(self.client, "psa_kwp_groups", None):
            fast = ["010C"]
        return fast, med, slow, use_atrv

    def _poll_loop(self) -> None:
        fast, med, slow, use_atrv = self._build_poll_plan()
        cycle = 0
        med_idx = 0
        slow_cache: Dict[str, Any] = {}
        med_cache: Dict[str, Any] = {}
        miss_counts: Dict[str, int] = {}
        dead_pids: set = set()
        psa_cache: Dict[str, Any] = {}
        psa_kwp_enabled = bool(getattr(self.client, "psa_kwp_groups", None))
        psa_kwp_misses = 0
        stype = (self.meta.get("type") or "cold_start").lower()
        is_cold = stype == "cold_start"
        has_uds_lambda = bool(getattr(self.client, "lambda_source", "")) and getattr(self.client, "lambda_source", "") not in ("0134", "0124", "0144")

        def _query_tracked(pid: str) -> Optional[Tuple[str, object]]:
            if pid in dead_pids:
                return None
            res = self.client.read_pid(pid)
            if res is not None:
                miss_counts.pop(pid, None)
                return res
            if pid != "010C":
                miss_counts[pid] = miss_counts.get(pid, 0) + 1
                if miss_counts[pid] >= 3:
                    dead_pids.add(pid)
            return None

        while not self._stop_evt.is_set():
            c_start = time.monotonic()
            row: Dict[str, Any] = {"t_ms": max(0, int(round((c_start - self.t0_mono) * 1000.0)))}
            try:
                if self.client.simulated:
                    snap = self.client._sim_sample()
                    row.update(snap)
                    time.sleep(0.19)
                else:
                    # 1. Fast priority PIDs (RPM, + Vbat / WOT)
                    for pid in fast:
                        if self._stop_evt.is_set():
                            break
                        res = _query_tracked(pid)
                        if res:
                            row[res[0]] = res[1]
                    if use_atrv and (is_cold or cycle % 6 == 0):
                        vb = self.client.read_voltage_atrv()
                        if vb is not None:
                            row["vbat_v"] = vb

                    # 1b. Native BMW/MINI D-CAN wideband lambda (UDS 22 F4 34 / MEV17 LAMSONI 22 5A 50)
                    if has_uds_lambda and (stype == "wot" or cycle % 2 == 0):
                        lam_v = self.client.read_lambda_best()
                        if lam_v is not None:
                            med_cache["lambda_eq"] = lam_v
                            row["lambda_eq"] = lam_v

                    # 2. Rotate 2 alive medium PIDs per cycle
                    alive_med = [p for p in med if p not in dead_pids]
                    if alive_med:
                        for _ in range(min(2, len(alive_med))):
                            if self._stop_evt.is_set():
                                break
                            pid = alive_med[med_idx % len(alive_med)]
                            med_idx += 1
                            res = _query_tracked(pid)
                            if res:
                                med_cache[res[0]] = res[1]
                                row[res[0]] = res[1]
                        for k, v in med_cache.items():
                            row.setdefault(k, v)

                    # 3. Query all slow PIDs on cycle 0, then 1 alive slow PID every 4 cycles
                    alive_slow = [p for p in slow if p not in dead_pids]
                    if alive_slow:
                        if cycle == 0:
                            for pid in alive_slow:
                                if self._stop_evt.is_set():
                                    break
                                res = _query_tracked(pid)
                                if res:
                                    slow_cache[res[0]] = res[1]
                                    row[res[0]] = res[1]
                        elif cycle % 4 == 0:
                            pid = alive_slow[(cycle // 4) % len(alive_slow)]
                            res = _query_tracked(pid)
                            if res:
                                slow_cache[res[0]] = res[1]
                                row[res[0]] = res[1]
                        for k, v in slow_cache.items():
                            row.setdefault(k, v)

                    # 4. PSA Bosch ME7.4.4 verified KWP2000 `21 <LID> 80 01` live groups (phys 0x10)
                    if psa_kwp_enabled and hasattr(self.client, "read_psa_kwp_groups"):
                        blk = self.client.read_psa_kwp_groups(cycle)
                        if blk:
                            psa_kwp_misses = 0
                            for k, v in blk.items():
                                if k in ("rpm", "vbat_v"):
                                    # Keep higher-resolution Mode 01 0C RPM (0.25 rpm) and READ_VBATT/ATRV voltage primary
                                    psa_cache[k] = v
                                    row.setdefault(k, v)
                                else:
                                    psa_cache[k] = v
                                    row[k] = v
                        else:
                            psa_kwp_misses += 1
                            if psa_kwp_misses >= 5:
                                psa_kwp_enabled = False
                        for k, v in psa_cache.items():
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
            elif not self._caught and self._prev_rpm is not None and self._prev_rpm < 50 and rpm >= 640:
                # Fast 1-shot catch on K-Line (~2-3 Hz) where RPM jumps straight from 0 to idle without mid-crank sample
                self._crank_count += 1
                self._caught = True
                with self._lock:
                    self.events.append({
                        "t_ms": self._prev_rpm_t_ms,
                        "kind": "crank_start",
                        "label": f"Demarreur auto #{self._crank_count} (rapide)",
                    })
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
        self._prev_rpm = float(rpm)
        self._prev_rpm_t_ms = t_ms

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            n = len(self.samples)
            dur = (self.samples[-1]["t_ms"] - self.samples[0]["t_ms"]) / 1000.0 if n >= 2 else 0.0
            hz = (n - 1) / dur if dur > 0.2 else 0.0
            tail = self.samples[-160:]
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
                    **(
                        {
                            "psa_ecu_id": getattr(self.client, "psa_ecu_id", ""),
                            "psa_kwp_variant": getattr(self.client, "psa_kwp_variant", ""),
                            "psa_kwp_groups": [f"21{g:02X}" for g in (getattr(self.client, "psa_kwp_groups", None) or [])],
                        }
                        if getattr(self.client, "psa_kwp_groups", None)
                        else {}
                    ),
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
