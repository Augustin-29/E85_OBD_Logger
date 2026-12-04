"""ELM327 OBD-II driver for E85 OBD Logger (Windows).

Supports:
- USB and Bluetooth Classic virtual COM ports (`pyserial`)
- Wi-Fi ELM327 adapters over TCP (default `192.168.0.10:35000`)
- Realistic built-in E85 cold-start / warm-drive simulator for offline testing

Privacy: never queries Mode 09 PID 02 (VIN).
"""

import math
import random
import re
import socket
import time
from typing import Dict, List, Optional, Set, Tuple

try:
    import serial  # type: ignore
    import serial.tools.list_ports  # type: ignore
    HAS_SERIAL = True
except Exception:
    serial = None
    HAS_SERIAL = False


# Canonical OBD-II Mode 01 PID catalog (strictly what is needed for E85 Stage 1 & cold-start tuning)
# Format: pid_hex -> (canonical_field_name, expected_data_bytes)
PID_CATALOG: Dict[str, Tuple[str, int]] = {
    "0103": ("fuel_loop", 2),
    "0104": ("load_pct", 1),
    "0105": ("clt_c", 1),
    "0106": ("stft_pct", 1),
    "0107": ("ltft_pct", 1),
    "010B": ("map_kpa", 1),
    "010C": ("rpm", 2),
    "010D": ("speed_kmh", 1),
    "010E": ("spark_deg", 1),
    "010F": ("iat_c", 1),
    "0110": ("maf_gs", 2),
    "0111": ("tps_pct", 1),
    "0114": ("o2_v", 2),
    "0123": ("rail_kpa", 2),
    "0124": ("lambda_eq", 4),
    "0134": ("lambda_eq", 4),
    "0142": ("vbat_v", 2),
    "0144": ("lambda_eq", 2),
    "0146": ("amb_obd_c", 1),
}

FUEL_LOOP_MAP = {
    1: "OL",        # Open loop due to insufficient engine temperature
    2: "CL",        # Closed loop using O2 feedback
    4: "OL_drive",  # Open loop due to engine load / decel cut
    8: "OL_fault",  # Open loop due to system failure
    16: "CL_fault", # Closed loop with feedback fault
}


def list_serial_ports() -> List[Tuple[str, str]]:
    """Return list of `(device, friendly_label)` for available Windows COM ports."""
    if not HAS_SERIAL:
        return []
    out: List[Tuple[str, str]] = []
    for p in sorted(serial.tools.list_ports.comports(), key=lambda x: x.device):
        desc = (p.description or "Port serie").strip()
        label = f"{p.device} — {desc}" if desc and p.device not in desc else desc or p.device
        out.append((p.device, label))
    return out


def _clean_hex_response(raw: str) -> str:
    """Strip prompts, whitespace, status text, and return uppercase hex frames concatenated."""
    lines = []
    for ln in re.split(r"[\r\n]+", raw or ""):
        s = ln.strip().upper()
        if not s or s == ">":
            continue
        if any(tok in s for tok in ("SEARCHING", "BUS INIT", "NO DATA", "UNABLE TO CONNECT", "STOPPED", "ERROR", "?")):
            continue
        # Strip ISO-TP multi-frame index prefix like `0:` `1:` if present
        if len(s) >= 2 and s[1] == ":" and s[0] in "0123456789ABCDEF":
            s = s[2:].strip()
        # Strip CAN single-byte total length line (e.g., `00A`)
        if re.fullmatch(r"[0-9A-F]{3}", s):
            continue
        hex_only = re.sub(r"[^0-9A-F]", "", s)
        if hex_only:
            lines.append(hex_only)
    return "".join(lines)


def _extract_mode01_bytes(raw: str, pid_hex: str, nbytes: int) -> Optional[List[int]]:
    """Extract data bytes following `41 <PID>` from an ELM327 response string."""
    h = _clean_hex_response(raw)
    marker = "41" + pid_hex[2:].upper()
    idx = h.find(marker)
    if idx < 0:
        return None
    start = idx + len(marker)
    need = nbytes * 2
    if len(h) < start + need:
        return None
    try:
        return [int(h[start + i * 2 : start + i * 2 + 2], 16) for i in range(nbytes)]
    except ValueError:
        return None


def decode_mode01_pid(pid_hex: str, raw: str) -> Optional[Tuple[str, object]]:
    """Decode an ELM327 Mode 01 response into `(canonical_field, value)`."""
    spec = PID_CATALOG.get(pid_hex.upper())
    if not spec:
        return None
    field, nbytes = spec
    data = _extract_mode01_bytes(raw, pid_hex, nbytes)
    if data is None:
        return None
    a = data[0]
    b = data[1] if len(data) > 1 else 0

    if pid_hex == "0103":
        return field, FUEL_LOOP_MAP.get(a, f"0x{a:02X}")
    if pid_hex in ("0104", "0111"):
        return field, round(a * 100.0 / 255.0, 1)
    if pid_hex in ("0105", "010F", "0146"):
        return field, round(float(a - 40), 1)
    if pid_hex in ("0106", "0107"):
        return field, round((a - 128) * 100.0 / 128.0, 2)
    if pid_hex in ("010B", "010D"):
        return field, float(a)
    if pid_hex == "010C":
        return field, round(((a * 256) + b) / 4.0, 1)
    if pid_hex == "010E":
        return field, round(a / 2.0 - 64.0, 1)
    if pid_hex == "0110":
        return field, round(((a * 256) + b) / 100.0, 2)
    if pid_hex == "0114":
        return field, round(a / 200.0, 3)
    if pid_hex == "0123":
        return field, float(((a * 256) + b) * 10)
    if pid_hex in ("0124", "0134", "0144"):
        lam = ((a * 256) + b) * 2.0 / 65536.0
        if 0.4 <= lam <= 2.5:
            return field, round(lam, 3)
        return None
    if pid_hex == "0142":
        return field, round(((a * 256) + b) / 1000.0, 2)
    return None


def decode_dtc_response(raw: str, mode_resp: str = "43") -> List[str]:
    """Decode Mode 03 (`43`) or Mode 07 (`47`) SAE J2012 DTC bytes into `['P0171', ...]`."""
    h = _clean_hex_response(raw)
    if not h or mode_resp not in h:
        return []
    prefixes = ("P", "C", "B", "U")
    codes: List[str] = []
    pos = 0
    while True:
        idx = h.find(mode_resp, pos)
        if idx < 0:
            break
        pos = idx + 2
        payload = h[pos:]
        # CAN responses start with a 1-byte DTC count right after 43/47 when length is odd number of bytes
        if len(payload) >= 2 and (len(payload) // 2) % 2 == 1:
            cnt = int(payload[:2], 16)
            if 0 <= cnt <= 20 and len(payload) >= 2 + cnt * 4:
                payload = payload[2 : 2 + cnt * 4]
        for i in range(0, len(payload) - 3, 4):
            chunk = payload[i : i + 4]
            if chunk == "0000":
                continue
            b1 = int(chunk[:2], 16)
            b2 = int(chunk[2:4], 16)
            p_char = prefixes[(b1 >> 6) & 0x03]
            d1 = (b1 >> 4) & 0x03
            d2 = b1 & 0x0F
            d3 = (b2 >> 4) & 0x0F
            d4 = b2 & 0x0F
            code = f"{p_char}{d1}{d2:X}{d3:X}{d4:X}"
            if code not in codes:
                codes.append(code)
        break
    return codes


def decode_supported_bitmap(raw: str, base_pid_int: int) -> Set[str]:
    """Decode `0100`, `0120`, `0140` 32-bit supported PID bitmask."""
    pid_hex = f"01{base_pid_int:02X}"
    data = _extract_mode01_bytes(raw, pid_hex, 4)
    if not data:
        return set()
    mask = (data[0] << 24) | (data[1] << 16) | (data[2] << 8) | data[3]
    out: Set[str] = set()
    for bit in range(32):
        if mask & (1 << (31 - bit)):
            p_num = base_pid_int + bit + 1
            out.add(f"01{p_num:02X}")
    return out


class BaseTransport:
    label: str = "Transport"

    def close(self) -> None:
        raise NotImplementedError

    def send_cmd(self, cmd: str, timeout_s: float = 2.0) -> str:
        raise NotImplementedError


class SerialTransport(BaseTransport):
    def __init__(self, port: str, baudrate: int = 38400, timeout_s: float = 1.2) -> None:
        if not HAS_SERIAL:
            raise RuntimeError("Le module pyserial n'est pas installe (pip install pyserial).")
        self._ser = serial.Serial(port=port, baudrate=baudrate, timeout=0.15, write_timeout=timeout_s)
        self.label = f"{port} @ {baudrate}"
        time.sleep(0.15)
        self._ser.reset_input_buffer()
        self._ser.reset_output_buffer()

    def close(self) -> None:
        try:
            if self._ser and self._ser.is_open:
                self._ser.close()
        except Exception:
            pass

    def send_cmd(self, cmd: str, timeout_s: float = 2.0) -> str:
        self._ser.reset_input_buffer()
        self._ser.write((cmd.strip() + "\r").encode("ascii", errors="ignore"))
        self._ser.flush()
        buf = bytearray()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            chunk = self._ser.read(self._ser.in_waiting or 1)
            if chunk:
                buf.extend(chunk)
                if b">" in chunk:
                    break
        return buf.decode("ascii", errors="ignore")


class WifiTransport(BaseTransport):
    def __init__(self, host: str = "192.168.0.10", port: int = 35000, timeout_s: float = 3.0) -> None:
        self._sock = socket.create_connection((host, int(port)), timeout=timeout_s)
        self._sock.settimeout(0.2)
        self.label = f"Wi-Fi {host}:{port}"

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass

    def send_cmd(self, cmd: str, timeout_s: float = 2.0) -> str:
        self._sock.sendall((cmd.strip() + "\r").encode("ascii", errors="ignore"))
        buf = bytearray()
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                chunk = self._sock.recv(512)
                if not chunk:
                    break
                buf.extend(chunk)
                if b">" in chunk:
                    break
            except socket.timeout:
                continue
        return buf.decode("ascii", errors="ignore")


class Elm327Client:
    """High-level ELM327 OBD-II client supporting real hardware and a realistic demo simulator."""

    def __init__(self) -> None:
        self._tr: Optional[BaseTransport] = None
        self.connected = False
        self.simulated = False
        self.adapter_id = ""
        self.protocol = ""
        self.supported_pids: List[str] = []
        self._sim_t0 = 0.0
        self._sim_amb_c = 3.5

    def connect_serial(self, port: str, baudrate: int = 0) -> None:
        """Connect to a COM port. If `baudrate == 0`, tries 38400 then 115200 then 9600."""
        self.disconnect()
        rates = [baudrate] if baudrate > 0 else [38400, 115200, 9600]
        last_err: Optional[Exception] = None
        for r in rates:
            tr = None
            try:
                tr = SerialTransport(port, baudrate=r)
                resp = tr.send_cmd("ATI", timeout_s=1.2)
                if "ELM" in resp.upper() or "OBD" in resp.upper() or "STN" in resp.upper() or ">" in resp:
                    self._tr = tr
                    self._init_adapter()
                    return
                tr.close()
            except Exception as exc:
                last_err = exc
                if tr:
                    tr.close()
        raise RuntimeError(f"Aucun adaptateur ELM327 detecte sur {port} ({last_err or 'pas de reponse'}).")

    def connect_wifi(self, host: str = "192.168.0.10", port: int = 35000) -> None:
        self.disconnect()
        self._tr = WifiTransport(host, port)
        try:
            self._init_adapter()
        except Exception:
            self.disconnect()
            raise

    def connect_simulator(self, ambient_temp_c: float = 3.5) -> None:
        self.disconnect()
        self.simulated = True
        self.connected = True
        self._sim_t0 = time.monotonic()
        self._sim_amb_c = float(ambient_temp_c)
        self.adapter_id = "Simulateur E85 (Demo hors-ligne)"
        self.protocol = "SIMULATION ISO 15765-4 CAN (500 kbps)"
        self.supported_pids = [
            "0103", "0104", "0105", "0106", "0107", "010B",
            "010C", "010D", "010E", "010F", "0111", "0114", "0142", "0144",
        ]

    def reset_sim_clock(self, ambient_temp_c: Optional[float] = None) -> None:
        self._sim_t0 = time.monotonic()
        if ambient_temp_c is not None:
            self._sim_amb_c = float(ambient_temp_c)

    def disconnect(self) -> None:
        if self._tr is not None:
            self._tr.close()
            self._tr = None
        self.connected = False
        self.simulated = False
        self.adapter_id = ""
        self.protocol = ""
        self.supported_pids = []

    def _init_adapter(self) -> None:
        assert self._tr is not None
        atz = self._tr.send_cmd("ATZ", timeout_s=2.5)
        time.sleep(0.25)
        self._tr.send_cmd("ATE0", timeout_s=1.0)   # echo off
        self._tr.send_cmd("ATL0", timeout_s=1.0)   # linefeeds off
        self._tr.send_cmd("ATS0", timeout_s=1.0)   # spaces off (faster!)
        self._tr.send_cmd("ATH0", timeout_s=1.0)   # headers off
        self._tr.send_cmd("ATAT1", timeout_s=1.0)  # adaptive timing
        self._tr.send_cmd("ATST32", timeout_s=1.0) # ~200 ms response timeout
        self._tr.send_cmd("ATSP0", timeout_s=1.0)  # auto protocol

        ati = self._tr.send_cmd("ATI", timeout_s=1.0)
        raw_id = (ati or atz).replace(">", "").strip()
        self.adapter_id = (raw_id.splitlines()[-1].strip() if raw_id else "ELM327") + f" ({self._tr.label})"

        # Wake ECU and probe supported PIDs
        r00 = self._tr.send_cmd("0100", timeout_s=5.0)
        sup: Set[str] = decode_supported_bitmap(r00, 0x00)
        if "0120" in sup:
            r20 = self._tr.send_cmd("0120", timeout_s=2.0)
            sup |= decode_supported_bitmap(r20, 0x20)
        if "0140" in sup:
            r40 = self._tr.send_cmd("0140", timeout_s=2.0)
            sup |= decode_supported_bitmap(r40, 0x40)

        # Fallback list if ECU answered slowly on key-on
        wanted = [p for p in sorted(PID_CATALOG.keys()) if (not sup or p in sup)]
        self.supported_pids = wanted

        dp = self._tr.send_cmd("ATDP", timeout_s=1.0).replace(">", "").strip()
        self.protocol = dp.splitlines()[-1].strip() if dp else "Auto"
        self.connected = True

    def read_voltage_atrv(self) -> Optional[float]:
        if self.simulated:
            return self._sim_sample().get("vbat_v")  # type: ignore[return-value]
        if not self._tr:
            return None
        resp = self._tr.send_cmd("ATRV", timeout_s=0.6)
        m = re.search(r"(\d{1,2}\.\d)", resp)
        if m:
            try:
                v = float(m.group(1))
                return round(v, 2) if 6.0 <= v <= 18.0 else None
            except ValueError:
                return None
        return None

    def read_pid(self, pid_hex: str) -> Optional[Tuple[str, object]]:
        if self.simulated:
            field = PID_CATALOG.get(pid_hex, ("", 0))[0]
            s = self._sim_sample()
            return (field, s[field]) if field in s else None
        if not self._tr:
            return None
        # Appending `1` tells ELM327 to stop after 1 ECU response frame (major speedup on CAN!)
        cmd = pid_hex
        resp = self._tr.send_cmd(cmd, timeout_s=0.8)
        return decode_mode01_pid(pid_hex, resp)

    def read_dtcs(self) -> Tuple[List[str], List[str]]:
        """Return `(stored_dtcs, pending_dtcs)` via Mode 03 and Mode 07."""
        if self.simulated:
            return ([], ["P0171"] if (time.monotonic() - self._sim_t0) > 25.0 else [])
        if not self._tr:
            return ([], [])
        r03 = self._tr.send_cmd("03", timeout_s=2.5)
        r07 = self._tr.send_cmd("07", timeout_s=2.5)
        return decode_dtc_response(r03, "43"), decode_dtc_response(r07, "47")

    def read_misfires_mode06(self) -> Dict[str, object]:
        """Best-effort Mode 06 misfire count check for CAN ECUs (MID 0xA2..0xA5, TID 0x0B/0x0C)."""
        if self.simulated:
            t = time.monotonic() - self._sim_t0
            return {"supported": True, "cylinders": {"1": 1 if t > 10 else 0, "2": 0, "3": 0, "4": 0}}
        if not self._tr:
            return {"supported": False, "cylinders": {}}
        cyls: Dict[str, int] = {}
        for idx, mid in enumerate(("A2", "A3", "A4", "A5"), 1):
            resp = self._tr.send_cmd(f"06{mid}", timeout_s=1.0)
            h = _clean_hex_response(resp)
            # ISO 15765-4 format: 46 <MID> <TID> <UASID> <VAL_HI> <VAL_LO> ...
            m = re.search(rf"46{mid}(?:0B|0C)[0-9A-F]{{2}}([0-9A-F]{{4}})", h)
            if m:
                cyls[str(idx)] = int(m.group(1), 16)
        return {"supported": bool(cyls), "cylinders": cyls}

    def _sim_sample(self) -> Dict[str, object]:
        """Generate a realistic E85 cold-start curve for offline testing & demo."""
        t = max(0.0, time.monotonic() - self._sim_t0)
        amb = self._sim_amb_c
        noise = random.uniform(-1.0, 1.0)

        if t < 3.0:
            # Key ON, engine OFF (pre-roll)
            rpm = 0.0
            vbat = 12.42 + noise * 0.02
            clt = amb + 0.5
            load = 0.0
            map_kpa = 101.0
            spark = 0.0
            stft = 0.0
            ltft = 8.6
            tps = 4.0
            lam = 1.00
            o2_v = 0.45
            loop = "OL"
        elif t < 5.7:
            # Starter cranking (2.7 s — slightly long E85 winter crank!)
            rpm = 245.0 + 35.0 * math.sin(t * 14.0) + noise * 12.0
            vbat = 9.95 + 0.25 * math.sin(t * 14.0) + noise * 0.06
            clt = amb + 0.6
            load = 42.0 + noise * 2.0
            map_kpa = 82.0 + noise * 2.0
            spark = 6.0 + noise * 0.5
            stft = 0.0
            ltft = 8.6
            tps = 7.5
            lam = 0.92
            o2_v = 0.46
            loop = "OL"
        elif t < 8.5:
            # Initial flare up to ~1580 RPM then settle
            u = (t - 5.7) / 2.8
            rpm = 1580.0 - 540.0 * u + noise * 18.0
            vbat = 13.4 + 0.9 * min(1.0, u * 1.5)
            clt = amb + 1.0 + u * 1.5
            load = 34.0 - 6.0 * u
            map_kpa = 46.0 - 8.0 * u
            spark = 12.5 + noise * 1.0
            stft = 0.0
            ltft = 8.6
            tps = 8.0
            lam = 0.88
            o2_v = 0.72
            loop = "OL"
        elif t < 13.0:
            # Slight E85 lean post-start dip around 680 RPM then recover
            u = (t - 8.5) / 4.5
            dip = -340.0 * math.exp(-((u - 0.35) ** 2) / 0.04)
            rpm = 1030.0 + dip + noise * 22.0
            vbat = 14.25 + noise * 0.04
            clt = amb + 2.5 + u * 4.0
            load = 29.0 + noise * 1.2
            map_kpa = 39.0 + noise * 1.5
            spark = 11.0 + noise * 1.2
            stft = 0.0
            ltft = 8.6
            tps = 6.2
            lam = 0.96
            o2_v = 0.38
            loop = "OL"
        else:
            # Warm-up idle (switches to closed loop at t = 18 s)
            dt = t - 13.0
            clt = min(88.0, amb + 6.5 + dt * 1.6)
            target_rpm = max(780.0, 1020.0 - (clt - amb) * 3.0)
            rpm = target_rpm + noise * 15.0
            vbat = 14.32 + noise * 0.03
            load = 22.5 + noise * 0.8
            map_kpa = 33.0 + noise * 0.8
            spark = 9.5 + noise * 0.8
            tps = 4.8
            ltft = 8.6
            if t < 18.0:
                loop = "OL"
                stft = 0.0
                lam = 0.95
                o2_v = 0.55
            else:
                loop = "CL"
                stft = 2.4 + 2.8 * math.sin(dt * 1.3) + noise * 0.4
                lam = 1.00 + 0.015 * math.sin(dt * 1.3)
                o2_v = 0.48 + 0.36 * math.sin(dt * 2.2)

        return {
            "rpm": round(max(0.0, rpm), 1),
            "vbat_v": round(vbat, 2),
            "clt_c": round(clt, 1),
            "iat_c": round(amb + 1.0 + max(0.0, (t - 15.0) * 0.08), 1),
            "load_pct": round(load, 1),
            "map_kpa": round(map_kpa, 1),
            "spark_deg": round(spark, 1),
            "stft_pct": round(stft, 2),
            "ltft_pct": round(ltft, 2),
            "tps_pct": round(tps, 1),
            "speed_kmh": 0.0,
            "lambda_eq": round(lam, 3),
            "o2_v": round(max(0.05, min(0.95, o2_v)), 3),
            "fuel_loop": loop,
        }
