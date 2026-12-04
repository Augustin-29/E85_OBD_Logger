"""ELM327 OBD-II driver for E85 OBD Logger (Windows).

Supports:
- USB and Bluetooth Classic virtual COM ports (`pyserial`)
- Bluetooth Low Energy / BLE 4.0-5.0 GATT adapters without COM port (`bleak`, WinRT)
- Wi-Fi ELM327 adapters over TCP (default `192.168.0.10:35000`)
- Realistic built-in E85 cold-start / warm-drive simulator for offline testing

Privacy: never queries Mode 09 PID 02 (VIN).
"""

import asyncio
import math
import random
import re
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from psa_kwp import (
    PSA_IAW48P2_GROUPS,
    PSA_ME744_CLASSIC_GROUPS,
    PSA_ME744_EXT_GROUPS,
    decode_kwp_17_dtcs,
    decode_psa_2180_id,
    decode_psa_me744_group,
    detect_psa_ecu_supplier,
    detect_psa_me744_variant,
    parse_hex_bytes,
)

try:
    import serial  # type: ignore
    import serial.tools.list_ports  # type: ignore
    HAS_SERIAL = True
except Exception:
    serial = None
    HAS_SERIAL = False

try:
    from bleak import BleakClient, BleakScanner  # type: ignore
    HAS_BLE = True
except Exception:
    BleakClient = None
    BleakScanner = None
    HAS_BLE = False


# Known ELM327 BLE GATT profiles: (label, service_uuid, notify_rx_uuid, write_tx_uuid)
BLE_PROFILES: List[Tuple[str, str, str, str]] = [
    ("FFF0 (Veepeak / Vgate / ELM327 BLE)", "0000fff0-0000-1000-8000-00805f9b34fb", "0000fff1-0000-1000-8000-00805f9b34fb", "0000fff2-0000-1000-8000-00805f9b34fb"),
    ("18F0 (Vgate iCar Pro / Konnwei BLE)", "000018f0-0000-1000-8000-00805f9b34fb", "00002af0-0000-1000-8000-00805f9b34fb", "00002af1-0000-1000-8000-00805f9b34fb"),
    ("FFE0 (HM-10 / Viecar / ELM327 BLE)",  "0000ffe0-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb"),
    ("FFE0-2 (HM-10 dual char)",            "0000ffe0-0000-1000-8000-00805f9b34fb", "0000ffe1-0000-1000-8000-00805f9b34fb", "0000ffe2-0000-1000-8000-00805f9b34fb"),
    ("Microchip / vLinker",                 "e7810a71-73ae-499d-8c15-faa9aef0c3f2", "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f", "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f"),
    ("Nordic UART (OBDLink CX)",            "6e400001-b5a3-f393-e0a9-e50e24dcca9e", "6e400003-b5a3-f393-e0a9-e50e24dcca9e", "6e400002-b5a3-f393-e0a9-e50e24dcca9e"),
]

_BLE_SKIP_SERVICES = {
    "00001800-0000-1000-8000-00805f9b34fb",  # Generic Access
    "00001801-0000-1000-8000-00805f9b34fb",  # Generic Attribute
    "0000180a-0000-1000-8000-00805f9b34fb",  # Device Information
    "0000180f-0000-1000-8000-00805f9b34fb",  # Battery Service
}

_BLE_OBD_NAME_HINTS = (
    "OBD", "ELM", "VLINK", "V-LINK", "VGATE", "ICAR", "VEEPEAK",
    "CARISTA", "VIECAR", "KONNWEI", "LELINK", "IOS-VLINK", "NEXAS", "TONWON", "BLED",
)

_BLE_OBD_SVC_UUIDS = {p[1] for p in BLE_PROFILES}

_ble_loop_lock = threading.Lock()
_ble_loop: Optional[asyncio.AbstractEventLoop] = None


def _get_ble_loop() -> asyncio.AbstractEventLoop:
    global _ble_loop
    with _ble_loop_lock:
        if _ble_loop is None or _ble_loop.is_closed():
            loop = asyncio.new_event_loop()
            th = threading.Thread(target=loop.run_forever, name="ble-asyncio-loop", daemon=True)
            th.start()
            _ble_loop = loop
        return _ble_loop


def _run_ble(coro: Any, timeout_s: float = 15.0) -> Any:
    fut = asyncio.run_coroutine_threadsafe(coro, _get_ble_loop())
    try:
        return fut.result(timeout=timeout_s)
    except Exception:
        fut.cancel()
        raise


def select_ble_gatt_chars(services: Sequence[Any]) -> Optional[Tuple[str, str, bool, str]]:
    """Pick `(rx_notify_uuid, tx_write_uuid, write_with_response, profile_label)` from a GATT service list.

    Each service must expose `.uuid` and `.characteristics` (with `.uuid` and `.properties`).
    """
    svc_map: Dict[str, Dict[str, Set[str]]] = {}
    for svc in services:
        su = str(svc.uuid).lower()
        chars: Dict[str, Set[str]] = {}
        for ch in getattr(svc, "characteristics", []) or []:
            chars[str(ch.uuid).lower()] = {str(p).lower() for p in (getattr(ch, "properties", []) or [])}
        svc_map[su] = chars

    # 1. Match known ELM327 BLE profiles first
    for label, su, rx_u, tx_u in BLE_PROFILES:
        chars = svc_map.get(su)
        if not chars or rx_u not in chars or tx_u not in chars:
            continue
        rx_p = chars[rx_u]
        tx_p = chars[tx_u]
        if not (rx_p & {"notify", "indicate"}):
            continue
        if not (tx_p & {"write", "write-without-response"}):
            continue
        write_resp = "write-without-response" not in tx_p
        return rx_u, tx_u, write_resp, label

    # 2. Generic fallback on any non-standard service exposing both notify and write
    for su, chars in svc_map.items():
        if su in _BLE_SKIP_SERVICES:
            continue
        rx_u = next((u for u, p in chars.items() if p & {"notify", "indicate"}), None)
        tx_u = next((u for u, p in chars.items() if p & {"write-without-response", "write"} and u != rx_u), None)
        if tx_u is None and rx_u is not None and (chars[rx_u] & {"write-without-response", "write"}):
            tx_u = rx_u
        if rx_u and tx_u:
            write_resp = "write-without-response" not in chars[tx_u]
            return rx_u, tx_u, write_resp, f"Auto ({su[:8]})"
    return None


def scan_ble_devices(timeout_s: float = 5.0) -> List[Tuple[str, str]]:
    """Scan nearby Bluetooth Low Energy devices and return `(address, friendly_label)` sorted with OBD first."""
    if not HAS_BLE:
        raise RuntimeError("Le module bleak n'est pas installe. Executez : pip install bleak")

    async def _do_scan():
        return await BleakScanner.discover(timeout=timeout_s, return_adv=True)

    found = _run_ble(_do_scan(), timeout_s=timeout_s + 6.0)
    scored: List[Tuple[int, int, str, str]] = []
    for addr, pair in found.items():
        dev, adv = pair
        name = (getattr(dev, "name", None) or getattr(adv, "local_name", None) or "").strip()
        adv_uuids = {str(u).lower() for u in (getattr(adv, "service_uuids", None) or [])}
        rssi = getattr(adv, "rssi", None)
        rssi_int = int(rssi) if isinstance(rssi, (int, float)) else -120

        name_up = name.upper()
        is_obd = bool(adv_uuids & _BLE_OBD_SVC_UUIDS) or any(h in name_up for h in _BLE_OBD_NAME_HINTS)
        if not name and not is_obd:
            # Skip unnamed random beacons unless they advertise a known OBD service UUID
            continue
        disp = name or "Adaptateur OBD BLE"
        tag = "[OBD] " if is_obd else ""
        rssi_txt = f" ({rssi_int} dBm)" if rssi is not None else ""
        label = f"{tag}{disp} — {addr}{rssi_txt}"
        scored.append((0 if is_obd else 1, -rssi_int, addr, label))

    scored.sort(key=lambda x: (x[0], x[1], x[3].lower()))
    return [(addr, label) for _, _, addr, label in scored]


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


class BleTransport(BaseTransport):
    """Bluetooth Low Energy (BLE 4.0/5.0 GATT) transport for ELM327 dongles (no COM port required)."""

    CHUNK_BYTES = 20  # Safe default ATT MTU payload for ELM327 BLE v1.5/v2.2 clones

    def __init__(self, address: str, name: str = "", connect_timeout_s: float = 12.0) -> None:
        if not HAS_BLE:
            raise RuntimeError("Le module bleak n'est pas installe. Executez : pip install bleak")
        self._address = address
        self._client = BleakClient(address, timeout=connect_timeout_s)
        self._buf_lock = threading.Lock()
        self._buf = bytearray()
        self._prompt_evt = threading.Event()
        self._rx_uuid = ""
        self._tx_uuid = ""
        self._write_resp = False
        self.profile_label = ""
        self.label = f"BLE {name or address}"

        async def _open() -> None:
            await self._client.connect()
            svcs = list(self._client.services)
            picked = select_ble_gatt_chars(svcs)
            if picked is None:
                await self._client.disconnect()
                raise RuntimeError(
                    "Aucun service UART/OBD GATT compatible trouve sur ce peripherique BLE. "
                    "Verifiez qu'il s'agit bien de votre adaptateur ELM327 (contact mis)."
                )
            self._rx_uuid, self._tx_uuid, self._write_resp, self.profile_label = picked
            await self._client.start_notify(self._rx_uuid, self._on_notify)

        try:
            _run_ble(_open(), timeout_s=connect_timeout_s + 5.0)
        except Exception:
            self.close()
            raise
        self.label = f"BLE {name or address} [{self.profile_label}]"

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        if not data:
            return
        with self._buf_lock:
            self._buf.extend(data)
            if b">" in data:
                self._prompt_evt.set()

    def close(self) -> None:
        client = self._client
        rx_uuid = self._rx_uuid
        self._client = None
        self._rx_uuid = ""
        self._tx_uuid = ""
        if client is None:
            return

        async def _shutdown() -> None:
            try:
                if client.is_connected:
                    if rx_uuid:
                        try:
                            await asyncio.wait_for(client.stop_notify(rx_uuid), timeout=0.6)
                        except Exception:
                            pass
                    try:
                        await asyncio.wait_for(client.disconnect(), timeout=1.0)
                    except Exception:
                        pass
            except Exception:
                pass

        try:
            _run_ble(_shutdown(), timeout_s=1.8)
        except Exception:
            pass

    def send_cmd(self, cmd: str, timeout_s: float = 2.5) -> str:
        client = self._client
        tx_uuid = self._tx_uuid
        if client is None or not tx_uuid:
            raise RuntimeError("Transport BLE ferme.")
        payload = (cmd.strip() + "\r").encode("ascii", errors="ignore")
        with self._buf_lock:
            self._buf.clear()
            self._prompt_evt.clear()

        async def _write() -> None:
            for i in range(0, len(payload), self.CHUNK_BYTES):
                chunk = payload[i : i + self.CHUNK_BYTES]
                try:
                    await client.write_gatt_char(tx_uuid, chunk, response=self._write_resp)
                except Exception:
                    # Some clones advertise write-without-response but require response=True (or vice versa)
                    self._write_resp = not self._write_resp
                    await client.write_gatt_char(tx_uuid, chunk, response=self._write_resp)

        _run_ble(_write(), timeout_s=max(2.0, timeout_s))
        self._prompt_evt.wait(timeout=timeout_s)
        with self._buf_lock:
            return bytes(self._buf).decode("ascii", errors="ignore")


class Elm327Client:
    """High-level ELM327 OBD-II client supporting real hardware and a realistic demo simulator."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._tr: Optional[BaseTransport] = None
        self.connected = False
        self.simulated = False
        self.adapter_id = ""
        self.protocol = ""
        self.supported_pids: List[str] = []
        self.lambda_source: str = ""
        self.lambda_label: str = ""
        self.psa_kwp_variant: str = ""  # "classic" | "ext" | ""
        self.psa_kwp_groups: List[int] = []
        self.psa_ecu_id: str = ""
        self._is_can = False
        self._elm_header_phys10 = False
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

    def connect_ble(self, address: str, name: str = "") -> None:
        """Connect to a Bluetooth Low Energy (BLE) ELM327 adapter via GATT (no COM port needed)."""
        self.disconnect()
        self._tr = BleTransport(address, name=name)
        try:
            self._init_adapter()
        except Exception:
            self.disconnect()
            raise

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
            "010C", "010D", "010E", "010F", "0111", "0114", "0134", "0142",
        ]
        self.lambda_source = "0134"
        self.lambda_label = "Simulé (0134 LSU)"

    def reset_sim_clock(self, ambient_temp_c: Optional[float] = None) -> None:
        self._sim_t0 = time.monotonic()
        if ambient_temp_c is not None:
            self._sim_amb_c = float(ambient_temp_c)

    def disconnect(self, wait: bool = True) -> None:
        tr = self._tr
        self._tr = None
        self.connected = False
        self.simulated = False
        self.adapter_id = ""
        self.protocol = ""
        self.supported_pids = []
        self.lambda_source = ""
        self.lambda_label = ""
        self.psa_kwp_variant = ""
        self.psa_kwp_groups = []
        self.psa_ecu_id = ""
        self._is_can = False
        self._elm_header_phys10 = False
        if tr is not None:
            if wait:
                try:
                    tr.close()
                except Exception:
                    pass
            else:
                threading.Thread(target=tr.close, name="elm-close-bg", daemon=True).start()

    def _set_header_phys10(self, enabled: bool) -> None:
        if not self._tr or self._is_can:
            return
        if enabled == self._elm_header_phys10:
            return
        self._tr.send_cmd("ATSH 81 10 F1" if enabled else "ATSH C1 33 F1", timeout_s=0.8)
        self._elm_header_phys10 = enabled

    def _req_psa_kwp_bytes(self, cmd_hex: str, timeout_s: float = 0.95) -> List[int]:
        """Send a KWP2000 physical (0x10) command through ELM327 and return parsed positive payload bytes."""
        tr = self._tr
        if not tr or self._is_can:
            return []
        with self._lock:
            self._set_header_phys10(True)
            raw = tr.send_cmd(cmd_hex, timeout_s=timeout_s)
        h = _clean_hex_response(raw)
        if not h:
            return []
        return parse_hex_bytes(h)

    def _extract_kwp_resp(self, cmd_bytes: List[int], timeout_s: float = 0.95) -> List[int]:
        raw_bytes = self._req_psa_kwp_bytes("".join(f"{b:02X}" for b in cmd_bytes), timeout_s=timeout_s)
        if not raw_bytes:
            return []
        pos_sid = (cmd_bytes[0] + 0x40) & 0xFF
        for i, b in enumerate(raw_bytes):
            if b == pos_sid:
                return raw_bytes[i:]
        if 0x7F in raw_bytes:
            idx = raw_bytes.index(0x7F)
            return raw_bytes[idx : idx + 3]
        return raw_bytes

    def _init_adapter(self) -> None:
        assert self._tr is not None
        atz = self._tr.send_cmd("ATZ", timeout_s=2.5)
        time.sleep(0.25)
        self._tr.send_cmd("ATE0", timeout_s=1.0)   # echo off
        self._tr.send_cmd("ATL0", timeout_s=1.0)   # linefeeds off
        self._tr.send_cmd("ATS0", timeout_s=1.0)   # spaces off (faster!)
        self._tr.send_cmd("ATH0", timeout_s=1.0)   # headers off
        self._tr.send_cmd("ATAT1", timeout_s=1.0)  # adaptive timing
        self._tr.send_cmd("ATST64", timeout_s=1.0) # ~400 ms timeout (plus fiable sur KWP2000 206 CC)
        self._tr.send_cmd("ATSP0", timeout_s=1.0)  # auto protocol
        self._elm_header_phys10 = False

        ati = self._tr.send_cmd("ATI", timeout_s=1.0)
        raw_id = (ati or atz).replace(">", "").strip()
        self.adapter_id = (raw_id.splitlines()[-1].strip() if raw_id else "ELM327") + f" ({self._tr.label})"

        # Wake ECU and probe supported PIDs
        r00 = self._tr.send_cmd("0100", timeout_s=5.0)
        sup: Set[str] = decode_supported_bitmap(r00, 0x00)
        got_r00 = _extract_mode01_bytes(r00, "0100", 4) is not None
        if "0120" in sup:
            r20 = self._tr.send_cmd("0120", timeout_s=2.0)
            sup |= decode_supported_bitmap(r20, 0x20)
        if "0140" in sup:
            r40 = self._tr.send_cmd("0140", timeout_s=2.0)
            sup |= decode_supported_bitmap(r40, 0x40)

        dp = self._tr.send_cmd("ATDP", timeout_s=1.0).replace(">", "").strip()
        self.protocol = dp.splitlines()[-1].strip() if dp else "Auto"
        is_can = "CAN" in self.protocol.upper() or "15765" in self.protocol.upper()
        self._is_can = is_can

        # Keep ONLY truly supported Mode 01 PIDs (never fake 13 PIDs when 0100 explicitly replied!)
        if got_r00:
            self.supported_pids = [p for p in sorted(PID_CATALOG.keys()) if p in sup]
        else:
            # 0100 did not answer: quick-probe core PIDs directly
            real_pids: List[str] = []
            for cand in ("010C", "0105", "010F", "0106", "0107", "010B", "010E", "0111", "0114", "0104", "0142"):
                if decode_mode01_pid(cand, self._tr.send_cmd(cand, timeout_s=0.65)) is not None:
                    real_pids.append(cand)
            self.supported_pids = real_pids

        # PSA Bosch ME7.4.4 KWP2000 (206 CC Non-Mux / Euro-2-3): 4-byte single-shot `21 <LID> 80 01` on phys 0x10
        self.psa_kwp_variant = ""
        self.psa_kwp_groups = []
        self.psa_ecu_id = ""
        is_kwp_or_unk = (not is_can) and (
            "14230" in self.protocol.upper() or "KWP" in self.protocol.upper() or not got_r00 or len(self.supported_pids) <= 4
        )
        if is_kwp_or_unk and len(self.supported_pids) <= 4:
            self._probe_psa_me744_kwp()

        # Test force du Lambda large bande (Bosch MEV17.2 MINI R55 : 0134 en priorite, meme absent de 0120)
        self.lambda_source = ""
        self.lambda_label = ""
        for pid_hex, lbl in (("0134", "OBD 0134 (large bande)"), ("0124", "OBD 0124 (large bande)"), ("0144", "OBD 0144 (consigne)")):
            if not is_can and pid_hex not in sup:
                continue
            resp = self._tr.send_cmd(pid_hex, timeout_s=0.9)
            if decode_mode01_pid(pid_hex, resp) is not None:
                self.lambda_source = pid_hex
                self.lambda_label = lbl
                if pid_hex not in self.supported_pids:
                    self.supported_pids.append(pid_hex)
                break

        self.connected = True

    def _probe_psa_me744_kwp(self) -> None:
        """Probe PSA Bosch ME7.4.4 read-only KWP2000 groups `21 Cx 80 01` on physical address 0x10."""
        if not self._tr or self._is_can:
            return
        # If auto-protocol stayed blank / failed init, try ISO 14230-4 fast init (ATSP5) explicitly
        if "AUTO" == self.protocol.strip().upper() or "9141" in self.protocol.upper():
            pass
        id_resp = self._extract_kwp_resp([0x21, 0x80], timeout_s=1.4)
        if not (id_resp and id_resp[0] == 0x61 and len(id_resp) >= 14):
            # Try ATSP5 (KWP2000 fast init) once if nothing answered Mode 01 either
            if not self.supported_pids:
                self._tr.send_cmd("ATSP5", timeout_s=0.8)
                self._tr.send_cmd("ATSH 81 10 F1", timeout_s=0.8)
                self._elm_header_phys10 = True
                id_resp = self._extract_kwp_resp([0x21, 0x80], timeout_s=2.5)
        supplier = ""
        if id_resp and id_resp[0] == 0x61 and len(id_resp) >= 14:
            self.psa_ecu_id = decode_psa_2180_id(id_resp)
            supplier = detect_psa_ecu_supplier(id_resp)

        # Probe 21 C0 80 01 first to cleanly detect ME7.4.4 classic (21B), ext (40B), or Marelli IAW48P2 (20B)
        c0 = self._extract_kwp_resp([0x21, 0xC0, 0x80, 0x01], timeout_s=1.1)
        var = detect_psa_me744_variant(0xC0, c0, supplier=supplier) if c0 else None
        groups: List[int] = []
        if var == "classic":
            for lid in PSA_ME744_CLASSIC_GROUPS:
                r = c0 if lid == 0xC0 else self._extract_kwp_resp([0x21, lid, 0x80, 0x01], timeout_s=0.95)
                if r and decode_psa_me744_group(lid, r, variant="classic"):
                    groups.append(lid)
        elif var == "ext":
            for lid in PSA_ME744_EXT_GROUPS:
                r = c0 if lid == 0xC0 else self._extract_kwp_resp([0x21, lid, 0x80, 0x01], timeout_s=0.95)
                if r and decode_psa_me744_group(lid, r, variant="ext"):
                    groups.append(lid)
        elif var == "iaw48p2":
            for lid in PSA_IAW48P2_GROUPS:
                r = c0 if lid == 0xC0 else self._extract_kwp_resp([0x21, lid, 0x80, 0x01], timeout_s=0.95)
                if r and decode_psa_me744_group(lid, r, variant="iaw48p2"):
                    groups.append(lid)
        else:
            # Fallback probe C4, C2, C1 in case C0 is unsupported on an early SW variant
            for lid in (0xC4, 0xC2, 0xC1):
                r = self._extract_kwp_resp([0x21, lid, 0x80, 0x01], timeout_s=0.95)
                v_hit = detect_psa_me744_variant(lid, r, supplier=supplier) if r else None
                if v_hit and decode_psa_me744_group(lid, r, variant=v_hit):
                    var = var or v_hit
                    groups.append(lid)

        if groups and var:
            self.psa_kwp_variant = var
            self.psa_kwp_groups = groups
            if "14230" not in self.protocol.upper() and "KWP" not in self.protocol.upper():
                self.protocol = "ISO 14230-4 KWP2000 (PSA phys 0x10)"
        else:
            # Restore functional OBD-II header if ECU did not expose PSA 21 Cx 80 01
            self._set_header_phys10(False)

    def read_voltage(self) -> Optional[float]:
        return self.read_voltage_atrv()

    def read_lambda_best(self) -> Optional[float]:
        if self.simulated:
            v = self._sim_sample().get("lambda_eq")
            return float(v) if isinstance(v, (int, float)) else None
        if not self.lambda_source:
            return None
        res = self.read_pid(self.lambda_source)
        return float(res[1]) if res and isinstance(res[1], (int, float)) else None

    def read_psa_kwp_groups(self, cycle: int = 0) -> Dict[str, object]:
        """Poll ROM-verified PSA ME7.4.4 `21 <LID> 80 01` telemetry group(s) for the current cycle."""
        if self.simulated or not self._tr or not self.psa_kwp_groups or not self.psa_kwp_variant:
            return {}
        out: Dict[str, object] = {}
        avail = self.psa_kwp_groups
        if self.psa_kwp_variant == "classic":
            if cycle == 0:
                to_read = list(avail)
            else:
                to_read = []
                if 0xC4 in avail:
                    to_read.append(0xC4)
                elif 0xC1 in avail:
                    to_read.append(0xC1)
                if 0xC2 in avail and (cycle % 2 == 0):
                    to_read.append(0xC2)
                if 0xC0 in avail and (cycle % 4 == 1):
                    to_read.append(0xC0)
                if not to_read:
                    to_read.append(avail[cycle % len(avail)])
        elif self.psa_kwp_variant == "iaw48p2":
            if cycle == 0:
                to_read = list(avail)
            else:
                to_read = [g for g in (0xC0, 0xC1) if g in avail]
                if 0xC2 in avail and (cycle % 2 == 0):
                    to_read.append(0xC2)
                if not to_read:
                    to_read.append(avail[cycle % len(avail)])
        else:
            if cycle == 0:
                to_read = list(avail)
            else:
                fast_ext = [g for g in (0xC0, 0xC1, 0xC4, 0xC6) if g in avail]
                slow_ext = [g for g in (0xC5, 0xC7) if g in avail]
                to_read = []
                if fast_ext:
                    to_read.append(fast_ext[cycle % len(fast_ext)])
                if slow_ext and (cycle % 4 == 2):
                    to_read.append(slow_ext[(cycle // 4) % len(slow_ext)])
        for lid in to_read:
            r = self._extract_kwp_resp([0x21, lid, 0x80, 0x01], timeout_s=0.90)
            dec = decode_psa_me744_group(lid, r, variant=self.psa_kwp_variant)
            if dec:
                out.update(dec)
        return out

    def read_psa_21a0_fallback(self) -> Dict[str, object]:
        # Deprecated: 21 A0 on ME7.4.4 is vehicle telecoding config, never live sensors.
        return {}

    def read_voltage_atrv(self) -> Optional[float]:
        if self.simulated:
            return self._sim_sample().get("vbat_v")  # type: ignore[return-value]
        tr = self._tr
        if not tr:
            return None
        with self._lock:
            resp = tr.send_cmd("ATRV", timeout_s=0.6)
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
        tr = self._tr
        if not tr:
            return None
        with self._lock:
            resp = tr.send_cmd(pid_hex, timeout_s=0.8)
        return decode_mode01_pid(pid_hex, resp)

    def read_dtcs(self) -> Tuple[List[str], List[str]]:
        """Return `(stored_dtcs, pending_dtcs)` via Mode 03/07 (with PSA KWP2000 `17 FF 00` fallback)."""
        if self.simulated:
            return ([], ["P0171"] if (time.monotonic() - self._sim_t0) > 25.0 else [])
        tr = self._tr
        if not tr:
            return ([], [])
        with self._lock:
            r03 = tr.send_cmd("03", timeout_s=2.5)
            r07 = tr.send_cmd("07", timeout_s=2.5)
        st, pd = decode_dtc_response(r03, "43"), decode_dtc_response(r07, "47")
        if not st and not pd and not self._is_can:
            prev_hdr = self._elm_header_phys10
            r17 = self._extract_kwp_resp([0x17, 0xFF, 0x00], timeout_s=1.2)
            if not prev_hdr:
                self._set_header_phys10(False)
            if r17 and r17[0] == 0x57:
                return decode_kwp_17_dtcs(r17)
        return st, pd

    def run_raw_diagnostic_scan(self) -> str:
        """Read-only raw hex probe (Mode 01 + PSA KWP2000 21 Cx 80 01). Never queries VIN (09 02)."""
        lines = [
            f"Adaptateur : {self.adapter_id}",
            f"Protocole  : {self.protocol}",
            f"PIDs OBD   : {', '.join(self.supported_pids) if self.supported_pids else 'aucun'}",
        ]
        if self.psa_ecu_id:
            lines.append(f"ID PSA     : {self.psa_ecu_id}")
        if self.psa_kwp_groups:
            gs = ", ".join(f"21{g:02X}" for g in self.psa_kwp_groups)
            lines.append(f"PSA ME7.4.4: variante {self.psa_kwp_variant} ({gs})")
        if self.simulated:
            lines.append("\n[Mode simulation : aucun calculateur physique interroge]")
            return "\n".join(lines)
        tr = self._tr
        if not tr:
            lines.append("\n[Non connecte]")
            return "\n".join(lines)

        lines.append("\n--- Mode 01 (OBD-II standard) ---")
        for cmd in ("0100", "0120", "0140", "0101", "0105", "0106", "0107", "010B", "010C", "010E", "010F", "0111", "0114", "0134", "0124", "0142"):
            with self._lock:
                raw = tr.send_cmd(cmd, timeout_s=0.75)
            hx = _clean_hex_response(raw)
            pretty = " ".join(hx[i : i + 2] for i in range(0, len(hx), 2)) if hx else "(pas de reponse)"
            lines.append(f"  {cmd:10s} -> {pretty}")

        if not self._is_can:
            prev_hdr = self._elm_header_phys10
            lines.append("\n--- KWP2000 PSA phys 0x10 (ATSH 81 10 F1) ---")
            for label, cb in (
                ("21 80", [0x21, 0x80]),
                ("21 8A", [0x21, 0x8A]),
                ("21 B1", [0x21, 0xB1]),
                ("21 FE", [0x21, 0xFE]),
                ("17 FF 00", [0x17, 0xFF, 0x00]),
            ):
                rb = self._extract_kwp_resp(cb, timeout_s=0.85)
                hx = " ".join(f"{b:02X}" for b in rb) if rb else "(pas de reponse)"
                lines.append(f"  {label:12s} -> {hx} ({len(rb)} B)")
            lines.append("\n--- PSA ME7.4.4 groupes live (21 Cx 80 01) ---")
            for lid in range(0xC0, 0xCA):
                rb = self._extract_kwp_resp([0x21, lid, 0x80, 0x01], timeout_s=0.85)
                hx = " ".join(f"{b:02X}" for b in rb) if rb else "(pas de reponse)"
                dec = decode_psa_me744_group(lid, rb, variant=self.psa_kwp_variant or "auto")
                note = f"  => {dec}" if dec else ""
                lines.append(f"  21 {lid:02X} 80 01  -> {hx} ({len(rb)} B){note}")
            if not prev_hdr:
                self._set_header_phys10(False)
        return "\n".join(lines)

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
