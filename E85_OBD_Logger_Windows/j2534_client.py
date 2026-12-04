"""Universal SAE J2534-1 (04.04) & Scanmatik 2 Pro (J2534-2 _PS) PassThru OBD-II / UDS client.

Features:
- Auto-discovers ALL J2534 PassThru drivers registered in Windows Registry (both 64-bit & WOW6432Node),
  prioritizing Scanmatik 2 Pro (SM2 Pro), plus Tactrix OpenPort, Mini-VCI, Godiag, DrewTech, etc.
- Seamless 32-bit DLL bridge from 64-bit Python / 64-bit PyInstaller `.exe` via `bridge32/sm2_bridge32.exe`,
  and direct `ctypes.WinDLL` for native 64-bit J2534 DLLs.
- Supports:
  * ISO 15765-4 / CAN 500 kbps standard OBD-II (`0x7DF -> 0x7E8/0x7E9`)
  * BMW / MINI D-CAN UDS (`0x6F1 -> 0x612`, DME `0x12`) on the SAME CAN filter (`0x600`) for
    wideband lambda (`22 F4 34`, `22 F4 24`, native Bosch MEV17.2 `LAMSONI` DID `22 5A 50` = u16/4096)
    when standard OBD `0134` / `0124` is not exposed or omitted from the `0120` bitmap!
  * K-Line ISO 14230-4 Fast Init (Pin 7, supports SM2 Pro `_PS` pin switch `J1962_PINS = 0x0700`
    and generic `PROTOCOL_ISO14230` fallback) trying `0x33` functional, `0x10`, `0x11`, and L-Line.
  * K-Line ISO 9141-2 / 5-baud slow init (`0x33`, `0x10`).
  * PSA non-EOBD Euro-2/3 `ME7.4.4` (206 CC Non-Mux) KWP2000 local block `21 A0` fallback.
- Privacy: NEVER sends Mode 09 PID 02 (never reads or stores VIN).
"""

import atexit
import ctypes
import os
import re
import struct
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    import winreg
except ImportError:
    winreg = None  # type: ignore

from elm327 import FUEL_LOOP_MAP, PID_CATALOG, decode_dtc_response
from psa_kwp import (
    PSA_IAW48P2_GROUPS,
    PSA_ME744_CLASSIC_GROUPS,
    PSA_ME744_EXT_GROUPS,
    decode_kwp_17_dtcs,
    decode_psa_2180_id,
    decode_psa_me744_group,
    detect_psa_ecu_supplier,
    detect_psa_me744_variant,
)

# SAE J2534-1 (04.04) & J2534-2 Scanmatik Pin-Switched (_PS) constants
PROTOCOL_ISO9141 = 3
PROTOCOL_ISO14230 = 4
PROTOCOL_CAN = 5
PROTOCOL_ISO9141_PS = 0x8002
PROTOCOL_ISO14230_PS = 0x8003

ISO9141_K_LINE_ONLY = 0x00001000
BAUD_CAN = 500000
BAUD_KLINE = 10400

PASS_FILTER = 0x00000001
SET_CONFIG = 0x02
READ_VBATT = 0x03
FIVE_BAUD_INIT = 0x04
FAST_INIT = 0x05
CLEAR_TX_BUFFER = 0x07
CLEAR_RX_BUFFER = 0x08

DATA_RATE = 0x01
LOOPBACK = 0x03
P1_MAX = 0x07
P3_MIN = 0x0A
P4_MIN = 0x0C
FIVE_BAUD_MOD = 0x21
J1962_PINS = 0x8001

TX_INDICATION = 0x0008
TX_MSG_TYPE = 0x0001

ERR_SUCCESS = 0x00
ERR_FAILED = 0x07

PYTHON_BITS = struct.calcsize("P") * 8

J2534_ERR_NAMES = {
    0x01: "ERR_NOT_SUPPORTED",
    0x02: "ERR_INVALID_CHANNEL_ID",
    0x03: "ERR_INVALID_PROTOCOL_ID",
    0x04: "ERR_NULL_PARAMETER",
    0x07: "ERR_FAILED",
    0x08: "ERR_DEVICE_NOT_CONNECTED",
    0x09: "ERR_TIMEOUT",
    0x0B: "ERR_EXCEEDED_LIMIT",
    0x0F: "ERR_BUFFER_EMPTY",
    0x10: "ERR_BUFFER_EMPTY",
    0x14: "ERR_DEVICE_IN_USE",
    0x15: "ERR_INVALID_MSG_ID",
}


def _resource_path(*parts: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(base, *parts)
    if os.path.exists(p):
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), *parts)


def detect_pe_bits(dll_path: str) -> int:
    try:
        with open(dll_path, "rb") as fh:
            hdr = fh.read(4096)
        if len(hdr) < 0x40 or hdr[:2] != b"MZ":
            return 0
        pe_off = struct.unpack_from("<I", hdr, 0x3C)[0]
        if pe_off + 6 > len(hdr):
            return 0
        machine = struct.unpack_from("<H", hdr, pe_off + 4)[0]
        return 32 if machine == 0x014C else (64 if machine == 0x8664 else 0)
    except OSError:
        return 0


def discover_j2534_devices() -> List[Dict[str, Any]]:
    """Discover ALL installed SAE J2534-1 (04.04) PassThru drivers on Windows (SM2 Pro first)."""
    found: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    if winreg is not None:
        views = [
            ("64-bit", getattr(winreg, "KEY_WOW64_64KEY", 0)),
            ("32-bit", getattr(winreg, "KEY_WOW64_32KEY", 0)),
        ]
        for view_lbl, flag in views:
            if not flag:
                continue
            try:
                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\PassThruSupport.04.04",
                    0,
                    winreg.KEY_READ | flag,
                ) as root:
                    idx = 0
                    while True:
                        try:
                            sub_name = winreg.EnumKey(root, idx)
                            idx += 1
                        except OSError:
                            break
                        try:
                            with winreg.OpenKey(root, sub_name) as sk:
                                lib_path, _ = winreg.QueryValueEx(sk, "FunctionLibrary")
                                try:
                                    disp_name, _ = winreg.QueryValueEx(sk, "Name")
                                except OSError:
                                    disp_name = sub_name
                                if not lib_path or not os.path.exists(lib_path):
                                    continue
                                norm = os.path.normcase(os.path.abspath(lib_path))
                                if norm in seen:
                                    continue
                                seen.add(norm)
                                bits = detect_pe_bits(lib_path)
                                low = f"{sub_name} {disp_name}".lower()
                                prio = 0 if ("sm2" in low or "scanmatik" in low) else 1
                                found.append({
                                    "name": str(disp_name or sub_name).strip(),
                                    "path": lib_path,
                                    "bits": bits,
                                    "source": view_lbl,
                                    "is_scanmatik": prio == 0,
                                    "priority": prio,
                                    "label": f"{str(disp_name or sub_name).strip()} ({bits}-bit)",
                                })
                        except OSError:
                            continue
            except OSError:
                continue

    for p in (
        r"C:\Program Files (x86)\Scanmatik\smj2534.dll",
        r"C:\Program Files\Scanmatik\smj2534.dll",
        r"C:\Program Files (x86)\Scanmatik\smj2534x64.dll",
        r"C:\Windows\System32\smj2534.dll",
        r"C:\Windows\SysWOW64\smj2534.dll",
    ):
        if not os.path.exists(p):
            continue
        norm = os.path.normcase(os.path.abspath(p))
        if norm in seen:
            continue
        seen.add(norm)
        bits = detect_pe_bits(p)
        found.append({
            "name": "Scanmatik 2 Pro (Standard)",
            "path": p,
            "bits": bits,
            "source": "Filesystem",
            "is_scanmatik": True,
            "priority": 0,
            "label": f"Scanmatik 2 Pro — {os.path.basename(p)} ({bits}-bit)",
        })

    found.sort(key=lambda d: (d["priority"], 0 if d["bits"] == PYTHON_BITS else 1, d["name"].lower()))
    return found


class _SubprocessBridge32:
    """Drives 32-bit J2534 PassThru DLLs from 64-bit Python via `bridge32/sm2_bridge32.exe`."""

    def __init__(self, dll_path: str) -> None:
        self.dll_path = dll_path
        self.backend_name = "Pont x86 (32-bit)"
        self.proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self.last_error_text = ""
        self.exe_path = _resource_path("bridge32", "sm2_bridge32.exe")
        if not os.path.exists(self.exe_path):
            raise FileNotFoundError(
                f"Pont J2534 32-bit introuvable ({self.exe_path}). "
                "Recompilez avec build_exe.bat ou utilisez une DLL J2534 64-bit."
            )
        self._start()
        atexit.register(self.shutdown)

    def _start(self) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [self.exe_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            creationflags=flags,
        )
        ok, parts = self._cmd(f"LOAD|{self.dll_path}")
        if not ok:
            detail = parts[1] if len(parts) > 1 else self.last_error_text or "Erreur chargement DLL"
            self.shutdown()
            raise OSError(f"Impossible de charger la DLL 32-bit ({os.path.basename(self.dll_path)}) : {detail}")

    def _cmd(self, line: str) -> Tuple[bool, List[str]]:
        with self._lock:
            if not self.proc or self.proc.poll() is not None:
                self._start()
            assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write(line + "\n")
            self.proc.stdin.flush()
            resp = self.proc.stdout.readline()
            if not resp:
                self.last_error_text = "Pont 32-bit interrompu"
                return False, ["999", self.last_error_text]
            toks = resp.strip().split("|")
            if toks[0] == "OK":
                return True, toks[1:]
            if len(toks) > 2 and toks[2]:
                self.last_error_text = toks[2]
            return False, toks[1:]

    def shutdown(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                try:
                    assert self.proc.stdin is not None
                    self.proc.stdin.write("QUIT\n")
                    self.proc.stdin.flush()
                    self.proc.wait(timeout=1.0)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
            self.proc = None

    def open(self) -> Tuple[int, int]:
        ok, p = self._cmd("OPEN")
        return (ERR_SUCCESS, int(p[0])) if ok else (int(p[0]) if p and p[0].isdigit() else ERR_FAILED, 0)

    def close(self, dev: int) -> int:
        ok, _ = self._cmd(f"CLOSE|{dev}")
        return ERR_SUCCESS if ok else ERR_FAILED

    def read_version(self, dev: int) -> Tuple[int, str, str, str]:
        ok, p = self._cmd(f"VERSION|{dev}")
        return (ERR_SUCCESS, p[0], p[1], p[2]) if ok and len(p) >= 3 else (ERR_FAILED, "", "", "")

    def read_vbatt_mv(self, dev: int) -> Tuple[int, int]:
        ok, p = self._cmd(f"VBATT|{dev}")
        return (ERR_SUCCESS, int(p[0])) if ok and p else (ERR_FAILED, 0)

    def connect(self, dev: int, proto: int, flags: int, baud: int) -> Tuple[int, int]:
        ok, p = self._cmd(f"CONNECT|{dev}|{proto}|{flags}|{baud}")
        return (ERR_SUCCESS, int(p[0])) if ok and p else (int(p[0]) if p and p[0].isdigit() else ERR_FAILED, 0)

    def disconnect(self, ch: int) -> int:
        ok, _ = self._cmd(f"DISCONNECT|{ch}")
        return ERR_SUCCESS if ok else ERR_FAILED

    def clear_rx(self, ch: int) -> int:
        self._cmd(f"CLEAR_RX|{ch}")
        return ERR_SUCCESS

    def set_config(self, ch: int, param: int, value: int) -> int:
        ok, _ = self._cmd(f"SET_CONFIG|{ch}|{param}|{value}")
        return ERR_SUCCESS if ok else ERR_FAILED

    def fast_init(self, ch: int, proto: int, tx: List[int]) -> Tuple[int, List[int]]:
        hx = "".join(f"{b & 0xFF:02X}" for b in tx)
        ok, p = self._cmd(f"FAST_INIT|{ch}|{proto}|0|{hx}")
        if ok:
            rh = p[0] if p else ""
            return ERR_SUCCESS, [int(rh[i : i + 2], 16) for i in range(0, len(rh) - 1, 2)]
        return ERR_FAILED, []

    def five_baud_init(self, ch: int, target: int) -> Tuple[int, List[int]]:
        ok, p = self._cmd(f"FIVE_BAUD_INIT|{ch}|{target & 0xFF}")
        if ok:
            rh = p[0] if p else ""
            return ERR_SUCCESS, [int(rh[i : i + 2], 16) for i in range(0, len(rh) - 1, 2)]
        return ERR_FAILED, []

    def start_filter(self, ch: int, proto: int, ftype: int, mask: List[int], pat: List[int]) -> Tuple[int, int]:
        mh = "".join(f"{b & 0xFF:02X}" for b in mask)
        ph = "".join(f"{b & 0xFF:02X}" for b in pat)
        ok, p = self._cmd(f"START_FILTER|{ch}|{proto}|{ftype}|{mh}|{ph}")
        return (ERR_SUCCESS, int(p[0])) if ok and p else (ERR_FAILED, 0)

    def write_msg(self, ch: int, proto: int, data: List[int], timeout_ms: int = 120, tx_flags: int = 0) -> int:
        hx = "".join(f"{b & 0xFF:02X}" for b in data)
        ok, _ = self._cmd(f"WRITE|{ch}|{proto}|{tx_flags}|{timeout_ms}|{hx}")
        return ERR_SUCCESS if ok else ERR_FAILED

    def read_msg(self, ch: int, timeout_ms: int = 50) -> Tuple[int, int, List[int]]:
        ok, p = self._cmd(f"READ|{ch}|{timeout_ms}")
        if ok and len(p) >= 4:
            hx = p[3]
            return ERR_SUCCESS, int(p[0]), [int(hx[i : i + 2], 16) for i in range(0, len(hx) - 1, 2)]
        return ERR_FAILED, 0, []


class _PASSTHRU_MSG(ctypes.Structure):
    _fields_ = [
        ("ProtocolID", ctypes.c_uint32),
        ("RxStatus", ctypes.c_uint32),
        ("TxFlags", ctypes.c_uint32),
        ("Timestamp", ctypes.c_uint32),
        ("DataSize", ctypes.c_uint32),
        ("ExtraDataIndex", ctypes.c_uint32),
        ("Data", ctypes.c_ubyte * 4128),
    ]


class _SCONFIG(ctypes.Structure):
    _fields_ = [("Parameter", ctypes.c_uint32), ("Value", ctypes.c_uint32)]


class _SCONFIG_LIST(ctypes.Structure):
    _fields_ = [("NumOfParams", ctypes.c_uint32), ("ConfigPtr", ctypes.POINTER(_SCONFIG))]


class _SBYTE_ARRAY(ctypes.Structure):
    _fields_ = [("NumOfBytes", ctypes.c_uint32), ("BytePtr", ctypes.POINTER(ctypes.c_ubyte))]


class _DirectCtypes:
    """Direct ctypes backend when DLL bitness matches Python bitness."""

    def __init__(self, dll_path: str) -> None:
        self.dll_path = dll_path
        self.backend_name = f"Direct {PYTHON_BITS}-bit"
        self.last_error_text = ""
        d = os.path.dirname(dll_path)
        if hasattr(os, "add_dll_directory") and os.path.isdir(d):
            self._cookie = os.add_dll_directory(d)
        self.dll = ctypes.WinDLL(dll_path)

    def _pull_err(self) -> None:
        buf = ctypes.create_string_buffer(256)
        try:
            self.dll.PassThruGetLastError(buf)
            self.last_error_text = buf.value.decode("ascii", errors="replace").strip()
        except Exception:
            pass

    def shutdown(self) -> None:
        pass

    def open(self) -> Tuple[int, int]:
        dev = ctypes.c_uint32(0)
        r = self.dll.PassThruOpen(None, ctypes.byref(dev))
        if r != ERR_SUCCESS:
            self._pull_err()
        return r, dev.value

    def close(self, dev: int) -> int:
        return int(self.dll.PassThruClose(ctypes.c_uint32(dev)))

    def read_version(self, dev: int) -> Tuple[int, str, str, str]:
        fw, dl, ap = (ctypes.create_string_buffer(128) for _ in range(3))
        r = self.dll.PassThruReadVersion(ctypes.c_uint32(dev), fw, dl, ap)
        if r == ERR_SUCCESS:
            return r, fw.value.decode("ascii", "replace"), dl.value.decode("ascii", "replace"), ap.value.decode("ascii", "replace")
        return r, "", "", ""

    def read_vbatt_mv(self, dev: int) -> Tuple[int, int]:
        mv = ctypes.c_uint32(0)
        r = self.dll.PassThruIoctl(ctypes.c_uint32(dev), ctypes.c_uint32(READ_VBATT), None, ctypes.byref(mv))
        return int(r), int(mv.value)

    def connect(self, dev: int, proto: int, flags: int, baud: int) -> Tuple[int, int]:
        ch = ctypes.c_uint32(0)
        r = self.dll.PassThruConnect(ctypes.c_uint32(dev), ctypes.c_uint32(proto), ctypes.c_uint32(flags), ctypes.c_uint32(baud), ctypes.byref(ch))
        if r != ERR_SUCCESS:
            self._pull_err()
        return int(r), int(ch.value)

    def disconnect(self, ch: int) -> int:
        return int(self.dll.PassThruDisconnect(ctypes.c_uint32(ch)))

    def clear_rx(self, ch: int) -> int:
        return int(self.dll.PassThruIoctl(ctypes.c_uint32(ch), ctypes.c_uint32(CLEAR_RX_BUFFER), None, None))

    def set_config(self, ch: int, param: int, value: int) -> int:
        cfg = _SCONFIG(Parameter=param, Value=value)
        lst = _SCONFIG_LIST(NumOfParams=1, ConfigPtr=ctypes.pointer(cfg))
        return int(self.dll.PassThruIoctl(ctypes.c_uint32(ch), ctypes.c_uint32(SET_CONFIG), ctypes.byref(lst), None))

    def fast_init(self, ch: int, proto: int, tx: List[int]) -> Tuple[int, List[int]]:
        m_tx = _PASSTHRU_MSG(ProtocolID=proto, DataSize=len(tx))
        for i, b in enumerate(tx):
            m_tx.Data[i] = b & 0xFF
        m_rx = _PASSTHRU_MSG(ProtocolID=proto)
        r = self.dll.PassThruIoctl(ctypes.c_uint32(ch), ctypes.c_uint32(FAST_INIT), ctypes.byref(m_tx), ctypes.byref(m_rx))
        return (ERR_SUCCESS, [m_rx.Data[i] for i in range(m_rx.DataSize)]) if r == ERR_SUCCESS else (int(r), [])

    def five_baud_init(self, ch: int, target: int) -> Tuple[int, List[int]]:
        ib = (ctypes.c_ubyte * 1)(target & 0xFF)
        ob = (ctypes.c_ubyte * 2)(0, 0)
        ia = _SBYTE_ARRAY(NumOfBytes=1, BytePtr=ib)
        oa = _SBYTE_ARRAY(NumOfBytes=2, BytePtr=ob)
        r = self.dll.PassThruIoctl(ctypes.c_uint32(ch), ctypes.c_uint32(FIVE_BAUD_INIT), ctypes.byref(ia), ctypes.byref(oa))
        return (ERR_SUCCESS, [ob[i] for i in range(oa.NumOfBytes)]) if r == ERR_SUCCESS else (int(r), [])

    def start_filter(self, ch: int, proto: int, ftype: int, mask: List[int], pat: List[int]) -> Tuple[int, int]:
        m = _PASSTHRU_MSG(ProtocolID=proto, DataSize=len(mask))
        p = _PASSTHRU_MSG(ProtocolID=proto, DataSize=len(pat))
        for i, b in enumerate(mask):
            m.Data[i] = b & 0xFF
        for i, b in enumerate(pat):
            p.Data[i] = b & 0xFF
        fid = ctypes.c_uint32(0)
        r = self.dll.PassThruStartMsgFilter(ctypes.c_uint32(ch), ctypes.c_uint32(ftype), ctypes.byref(m), ctypes.byref(p), None, ctypes.byref(fid))
        return int(r), int(fid.value)

    def write_msg(self, ch: int, proto: int, data: List[int], timeout_ms: int = 120, tx_flags: int = 0) -> int:
        m = _PASSTHRU_MSG(ProtocolID=proto, TxFlags=tx_flags, DataSize=len(data))
        for i, b in enumerate(data):
            m.Data[i] = b & 0xFF
        cnt = ctypes.c_uint32(1)
        r = self.dll.PassThruWriteMsgs(ctypes.c_uint32(ch), ctypes.byref(m), ctypes.byref(cnt), ctypes.c_uint32(timeout_ms))
        return int(r)

    def read_msg(self, ch: int, timeout_ms: int = 50) -> Tuple[int, int, List[int]]:
        m = _PASSTHRU_MSG()
        cnt = ctypes.c_uint32(1)
        r = self.dll.PassThruReadMsgs(ctypes.c_uint32(ch), ctypes.byref(m), ctypes.byref(cnt), ctypes.c_uint32(timeout_ms))
        if r == ERR_SUCCESS and cnt.value > 0:
            return ERR_SUCCESS, int(m.RxStatus), [m.Data[i] for i in range(m.DataSize)]
        return int(r), 0, []


def decode_mode01_bytes(pid_int: int, data: List[int]) -> Optional[Tuple[str, object]]:
    """Decode raw Mode 01 data bytes (after `41 <PID>`) into `(canonical_field, value)`."""
    pid_hex = f"01{pid_int:02X}"
    spec = PID_CATALOG.get(pid_hex)
    if not spec or len(data) < spec[1]:
        return None
    field = spec[0]
    a = data[0]
    b = data[1] if len(data) > 1 else 0
    if pid_int == 0x03:
        return field, FUEL_LOOP_MAP.get(a, f"0x{a:02X}")
    if pid_int in (0x04, 0x11):
        return field, round(a * 100.0 / 255.0, 1)
    if pid_int in (0x05, 0x0F, 0x46):
        return field, round(float(a - 40), 1)
    if pid_int in (0x06, 0x07):
        return field, round((a - 128) * 100.0 / 128.0, 2)
    if pid_int in (0x0B, 0x0D):
        return field, float(a)
    if pid_int == 0x0C:
        return field, round(((a << 8) | b) / 4.0, 1)
    if pid_int == 0x0E:
        return field, round(a / 2.0 - 64.0, 1)
    if pid_int == 0x10:
        return field, round(((a << 8) | b) / 100.0, 2)
    if pid_int == 0x14:
        return field, round(a / 200.0, 3)
    if pid_int == 0x23:
        return field, float(((a << 8) | b) * 10)
    if pid_int in (0x24, 0x34, 0x44):
        lam = ((a << 8) | b) * 2.0 / 65536.0
        return (field, round(lam, 3)) if 0.40 <= lam <= 2.50 else None
    if pid_int == 0x42:
        return field, round(((a << 8) | b) / 1000.0, 2)
    return None


def decode_psa_21a0_block(resp: List[int]) -> Dict[str, object]:
    """Deprecated: `21 A0` on Bosch ME7.4.4 is the 24-byte vehicle telecoding table (`0xF0CBE`),
    NOT live sensors. Always returns `{}` so bogus values are never emitted."""
    _ = resp
    return {}


def decode_mev17_lamsoni(resp: List[int]) -> Optional[float]:
    """Decode BMW/MINI Bosch MEV17.2/MEV17.4 UDS `22 5A 50` (`62 5A 50 hi lo` -> raw / 4096.0 λ)."""
    if not resp or len(resp) < 5 or resp[0] != 0x62 or resp[1] != 0x5A or resp[2] != 0x50:
        return None
    lam = ((resp[3] << 8) | resp[4]) * 0.000244140625
    return round(lam, 3) if 0.40 <= lam <= 2.50 else None


def _unpack_kwp_frame(data: List[int]) -> List[int]:
    if not data:
        return []
    fmt = data[0]
    if len(data) >= 4 and (fmt & 0x80) != 0 and data[1] in (0xF1, 0xF0, 0xF2, 0xFE):
        if (fmt & 0x3F) != 0:
            plen = fmt & 0x3F
            return data[3 : 3 + plen]
        plen = data[3]
        return data[4 : 4 + plen]
    if len(data) >= 4 and data[0] == 0x48 and data[1] == 0x6B:
        return data[3:]
    if len(data) >= 2 and 1 <= fmt <= 0x3F and len(data) >= 1 + fmt:
        return data[1 : 1 + fmt]
    return data


class J2534Client:
    """High-level J2534 PassThru client sharing the exact `Elm327Client` interface for `SessionRecorder`."""

    KLINE_P3_MIN_S = 0.062
    KLINE_TIDLE_S = 0.36
    KLINE_KEEPALIVE_S = 4.2

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._be: Any = None
        self._dev_id: Optional[int] = None
        self._ch_id: Optional[int] = None
        self._ch_proto: int = 0
        self._is_can = False
        self._is_scanmatik = False
        self._kline_mode: Optional[str] = None  # FUNC_33 | PHYS_10 | PHYS_11 | SLOW_33 | SLOW_10
        self._kline_active = False
        self._last_kline_bus = 0.0
        self._last_kline_rx = 0.0
        self._kline_timeouts = 0
        self._last_kw: List[int] = []

        self.connected = False
        self.simulated = False
        self.adapter_id = ""
        self.protocol = ""
        self.supported_pids: List[str] = []
        self.lambda_source: str = ""  # "0134" | "0124" | "uds_f434" | "uds_f424" | "mev17_5a50" | "0144" | ""
        self.lambda_label: str = ""
        self.psa_kwp_variant: str = ""  # "classic" | "ext" | ""
        self.psa_kwp_groups: List[int] = []
        self.psa_ecu_id: str = ""

    def connect(self, dll_path: str, device_name: str = "J2534 VCI", bus_pref: str = "auto") -> None:
        """Open a J2534 device and auto-connect to the engine ECU (`auto` | `can` | `kwp_fast` | `iso_5baud`)."""
        self.disconnect()
        if not dll_path or not os.path.exists(dll_path):
            raise FileNotFoundError("DLL J2534 introuvable. Installez le pilote de votre interface (ex : Scanmatik 2).")
        bits = detect_pe_bits(dll_path)
        if bits == PYTHON_BITS:
            self._be = _DirectCtypes(dll_path)
        elif PYTHON_BITS == 64 and bits == 32:
            self._be = _SubprocessBridge32(dll_path)
        else:
            raise OSError(f"Architecture DLL non supportée : {bits}-bit sous Python {PYTHON_BITS}-bit.")

        self._is_scanmatik = ("smj2534" in dll_path.lower()) or ("scanmatik" in device_name.lower())
        ret, dev_id = self._be.open()
        if ret != ERR_SUCCESS:
            err = f"{J2534_ERR_NAMES.get(ret, hex(ret))} {self._be.last_error_text}".strip()
            self.disconnect()
            raise RuntimeError(f"Impossible d'ouvrir l'interface J2534 ({err}). Vérifiez le câble USB.")
        self._dev_id = dev_id
        _, fw, dl, _ = self._be.read_version(dev_id)
        fw_clean = fw.strip()
        fw_tag = (f" {fw_clean}" if fw_clean.upper().startswith("FW") else f" FW {fw_clean}") if fw_clean else ""
        self.adapter_id = f"{device_name}{fw_tag} [{self._be.backend_name}]"

        # Probe bus in preferred order
        connected_ok = False
        if bus_pref in ("auto", "can"):
            if self._try_connect_can():
                connected_ok = True
        if not connected_ok and bus_pref in ("auto", "kwp_fast"):
            if self._try_connect_kline(slow_5baud=False):
                connected_ok = True
        if not connected_ok and bus_pref in ("auto", "iso_5baud"):
            if self._try_connect_kline(slow_5baud=True):
                connected_ok = True

        if not connected_ok:
            # Keep VCI open only? Better fail explicitly so user checks ignition ON!
            vb = self.read_voltage()
            vb_hint = f" (Batterie lue : {vb:.2f} V)" if vb is not None else ""
            self.disconnect()
            raise RuntimeError(
                f"Interface J2534 ouverte{vb_hint}, mais aucun calculateur moteur n'a répondu.\n"
                "Vérifiez que le contact est mis (moteur coupé) et que la prise OBD est bien branchée."
            )

        self._discover_pids_and_lambda()
        self.connected = True

    def disconnect(self) -> None:
        with self._lock:
            self._close_channel()
            if self._be is not None and self._dev_id is not None:
                try:
                    self._be.close(self._dev_id)
                except Exception:
                    pass
                self._dev_id = None
            if self._be is not None:
                try:
                    self._be.shutdown()
                except Exception:
                    pass
                self._be = None
            self.connected = False
            self._is_can = False
            self._kline_mode = None
            self._kline_active = False
            self.adapter_id = ""
            self.protocol = ""
            self.supported_pids = []
            self.lambda_source = ""
            self.lambda_label = ""
            self.psa_kwp_variant = ""
            self.psa_kwp_groups = []
            self.psa_ecu_id = ""

    def _close_channel(self) -> None:
        if self._be is not None and self._ch_id is not None:
            try:
                self._be.disconnect(self._ch_id)
            except Exception:
                pass
        self._ch_id = None
        self._ch_proto = 0
        self._kline_active = False

    # -------------------- CAN / BMW D-CAN 500 kbps --------------------
    def _open_can_channel(self) -> bool:
        if self._dev_id is None or self._be is None:
            return False
        self._close_channel()
        ret, ch = self._be.connect(self._dev_id, PROTOCOL_CAN, 0, BAUD_CAN)
        if ret != ERR_SUCCESS:
            return False
        self._ch_id = ch
        self._ch_proto = PROTOCOL_CAN
        # Single mask 0x600 receives BOTH 0x6xx (BMW/MINI D-CAN 0x612) AND 0x7xx (OBD-II 0x7E8/0x7E9)!
        fr, _ = self._be.start_filter(ch, PROTOCOL_CAN, PASS_FILTER, [0, 0, 6, 0], [0, 0, 6, 0])
        if fr != ERR_SUCCESS:
            self._be.start_filter(ch, PROTOCOL_CAN, PASS_FILTER, [0, 0, 0, 0], [0, 0, 0, 0])
        return True

    def _write_can(self, can_id: int, payload8: List[int]) -> int:
        assert self._be is not None and self._ch_id is not None
        frame = [(can_id >> 24) & 0xFF, (can_id >> 16) & 0xFF, (can_id >> 8) & 0xFF, can_id & 0xFF] + list(payload8[:8])
        return self._be.write_msg(self._ch_id, PROTOCOL_CAN, frame, timeout_ms=100)

    def _read_can(self, timeout_ms: int = 30) -> Tuple[Optional[int], List[int]]:
        assert self._be is not None and self._ch_id is not None
        r, rx_st, raw = self._be.read_msg(self._ch_id, timeout_ms)
        if r != ERR_SUCCESS or len(raw) < 5 or (rx_st & (TX_INDICATION | TX_MSG_TYPE)):
            return None, []
        cid = (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]
        return cid, raw[4:]

    def _req_obd_can(self, service: List[int], timeout_s: float = 0.24) -> Optional[List[int]]:
        with self._lock:
            if not self._is_can or self._ch_id is None:
                return None
            self._be.clear_rx(self._ch_id)
            frame = [len(service) & 0x0F] + list(service[:7])
            frame.extend([0x00] * (8 - len(frame)))
            if self._write_can(0x7DF, frame) != ERR_SUCCESS:
                return None
            rx_buf: List[int] = []
            exp_len: Optional[int] = None
            t0 = time.monotonic()
            while (time.monotonic() - t0) < timeout_s:
                cid, data = self._read_can(25)
                if cid not in (0x7E8, 0x7E9) or not data:
                    continue
                pci = (data[0] & 0xF0) >> 4
                if pci == 0:
                    return data[1 : 1 + (data[0] & 0x0F)]
                if pci == 1 and len(data) >= 3:
                    exp_len = ((data[0] & 0x0F) << 8) | data[1]
                    rx_buf.extend(data[2:8])
                    self._write_can(cid - 8, [0x30, 0, 0, 0, 0, 0, 0, 0])
                    t0 = time.monotonic()
                elif pci == 2 and exp_len is not None:
                    rx_buf.extend(data[1:8])
                    if len(rx_buf) >= exp_len:
                        return rx_buf[:exp_len]
            return None

    def _req_bmw_dcan(self, ecu_addr: int, service: List[int], timeout_s: float = 0.25) -> Optional[List[int]]:
        """BMW/MINI D-CAN extended addressing (`0x6F1 -> 0x600 + ecu_addr`, DME = `0x12`)."""
        with self._lock:
            if not self._is_can or self._ch_id is None or len(service) > 6:
                return None
            self._be.clear_rx(self._ch_id)
            rx_id = 0x600 + (ecu_addr & 0xFF)
            frame = [ecu_addr & 0xFF, len(service) & 0x0F] + list(service)
            frame.extend([0xFF] * (8 - len(frame)))
            if self._write_can(0x6F1, frame) != ERR_SUCCESS:
                return None
            rx_buf: List[int] = []
            exp_len: Optional[int] = None
            t0 = time.monotonic()
            while (time.monotonic() - t0) < timeout_s:
                cid, data = self._read_can(25)
                if cid != rx_id or len(data) < 2 or data[0] != 0xF1:
                    continue
                pci = (data[1] & 0xF0) >> 4
                if pci == 0:
                    pl = data[2 : 2 + (data[1] & 0x0F)]
                    if len(pl) >= 3 and pl[0] == 0x7F and pl[2] == 0x78:
                        t0 = time.monotonic() + 0.8
                        continue
                    return pl
                if pci == 1 and len(data) >= 4:
                    exp_len = ((data[1] & 0x0F) << 8) | data[2]
                    rx_buf.extend(data[3:8])
                    self._write_can(0x6F1, [ecu_addr & 0xFF, 0x30, 0, 0, 0xFF, 0xFF, 0xFF, 0xFF])
                    t0 = time.monotonic()
                elif pci == 2 and exp_len is not None:
                    rx_buf.extend(data[2:8])
                    if len(rx_buf) >= exp_len:
                        return rx_buf[:exp_len]
            return None

    def _try_connect_can(self) -> bool:
        if not self._open_can_channel():
            return False
        self._is_can = True
        r = self._req_obd_can([0x01, 0x00], timeout_s=0.35) or self._req_obd_can([0x01, 0x0C], timeout_s=0.35)
        if r and len(r) >= 2 and r[0] == 0x41:
            self.protocol = "J2534 CAN 500 kbps (ISO 15765-4)"
            return True
        self._is_can = False
        self._close_channel()
        return False

    # -------------------- K-Line ISO 14230 / ISO 9141 (Pin 7) --------------------
    def _open_kline_channel(self, proto_std: int, proto_ps: int, use_l_line: bool = False) -> bool:
        if self._dev_id is None or self._be is None:
            return False
        self._close_channel()
        flags = 0 if use_l_line else ISO9141_K_LINE_ONLY
        tried = [(proto_ps, True), (proto_std, False)] if self._is_scanmatik else [(proto_std, False)]
        for proto, is_ps in tried:
            ret, ch = self._be.connect(self._dev_id, proto, flags, BAUD_KLINE)
            if ret == ERR_SUCCESS:
                self._ch_id = ch
                self._ch_proto = proto
                if is_ps:
                    self._be.set_config(ch, J1962_PINS, 0x0700)  # Pin 7 K-Line
                self._be.set_config(ch, LOOPBACK, 0)
                self._be.set_config(ch, P1_MAX, 40)
                self._be.set_config(ch, P3_MIN, 55)
                self._be.set_config(ch, P4_MIN, 5)
                self._be.start_filter(ch, proto, PASS_FILTER, [0x00], [0x00])
                return True
        return False

    def _kline_wait_p3(self) -> None:
        dt = time.monotonic() - self._last_kline_bus
        if dt < self.KLINE_P3_MIN_S:
            time.sleep(self.KLINE_P3_MIN_S - dt)

    def _kline_wait_tidle(self) -> None:
        dt = time.monotonic() - self._last_kline_bus
        if dt < self.KLINE_TIDLE_S:
            time.sleep(self.KLINE_TIDLE_S - dt)

    def _kline_read_payload(self, timeout_s: float = 0.34) -> Optional[List[int]]:
        assert self._be is not None and self._ch_id is not None
        t0 = time.monotonic()
        while (time.monotonic() - t0) < timeout_s:
            r, rx_st, raw = self._be.read_msg(self._ch_id, 45)
            if r != ERR_SUCCESS or not raw or (rx_st & (TX_INDICATION | TX_MSG_TYPE)):
                continue
            pl = _unpack_kwp_frame(raw)
            if not pl:
                continue
            if len(pl) >= 3 and pl[0] == 0x7F and pl[2] == 0x78:
                t0 = time.monotonic() + 0.8
                continue
            self._last_kline_rx = time.monotonic()
            self._last_kline_bus = self._last_kline_rx
            return pl
        return None

    def _kline_init_mode(self, mode: str) -> bool:
        assert self._be is not None and self._ch_id is not None
        self._kline_wait_tidle()
        self._be.clear_rx(self._ch_id)
        if mode in ("SLOW_33", "SLOW_10"):
            addr = 0x33 if mode == "SLOW_33" else 0x10
            r, kw = self._be.five_baud_init(self._ch_id, addr)
            self._last_kline_bus = time.monotonic()
            if r == ERR_SUCCESS:
                self._last_kw = kw
                self._last_kline_rx = self._last_kline_bus
                self._kline_active = True
                self._kline_timeouts = 0
                time.sleep(0.065)
                return True
            return False

        init_map = {
            "FUNC_33": [0xC1, 0x33, 0xF1, 0x81],
            "PHYS_10": [0x81, 0x10, 0xF1, 0x81],
            "PHYS_11": [0x81, 0x11, 0xF1, 0x81],
        }
        frame = init_map.get(mode, [0xC1, 0x33, 0xF1, 0x81])
        r, rx = self._be.fast_init(self._ch_id, self._ch_proto, frame)
        self._last_kline_bus = time.monotonic()
        if r == ERR_SUCCESS and rx:
            self._last_kline_rx = self._last_kline_bus
            self._kline_active = True
            self._kline_timeouts = 0
            time.sleep(0.065)
            return True
        return False

    def _req_kline(self, service: List[int], timeout_s: float = 0.32, force_phys10: bool = False) -> Optional[List[int]]:
        with self._lock:
            if self._is_can or self._ch_id is None or not self._kline_mode:
                return None
            expired = (time.monotonic() - self._last_kline_rx) > self.KLINE_KEEPALIVE_S
            if not self._kline_active or expired or self._kline_timeouts >= 3:
                if not self._kline_init_mode(self._kline_mode):
                    self._kline_active = False
                    return None
            self._kline_wait_p3()
            self._be.clear_rx(self._ch_id)
            slen = len(service) & 0x3F
            if force_phys10:
                tx = [0x80 | slen, 0x10, 0xF1] + list(service)
            elif self._kline_mode == "FUNC_33":
                tx = [0xC0 | slen, 0x33, 0xF1] + list(service)
            elif self._kline_mode == "PHYS_11":
                tx = [0x80 | slen, 0x11, 0xF1] + list(service)
            elif self._kline_mode in ("SLOW_33", "SLOW_10") and self._last_kw in ([0x08, 0x08], [0x94, 0x94]):
                tx = [0x68, 0x6A, 0xF1] + list(service)
            else:
                tx = [0x80 | slen, 0x10, 0xF1] + list(service)
            if self._be.write_msg(self._ch_id, self._ch_proto, tx, timeout_ms=160) != ERR_SUCCESS:
                self._kline_active = False
                return None
            self._last_kline_bus = time.monotonic()
            pl = self._kline_read_payload(timeout_s)
            if pl is None:
                self._kline_timeouts += 1
            else:
                self._kline_timeouts = 0
            return pl

    def _try_connect_kline(self, slow_5baud: bool = False) -> bool:
        self._is_can = False
        if slow_5baud:
            if not self._open_kline_channel(PROTOCOL_ISO9141, PROTOCOL_ISO9141_PS, use_l_line=False):
                return False
            for mode in ("SLOW_33", "SLOW_10"):
                self._kline_mode = mode
                if self._kline_init_mode(mode):
                    r = self._req_kline([0x01, 0x00]) or self._req_kline([0x01, 0x0C])
                    if r and r[0] == 0x41:
                        self.protocol = f"J2534 K-Line 5-Baud Pin 7 ({mode})"
                        return True
            self._close_channel()
            return False

        for use_l in (False, True):
            if not self._open_kline_channel(PROTOCOL_ISO14230, PROTOCOL_ISO14230_PS, use_l_line=use_l):
                continue
            for mode in ("FUNC_33", "PHYS_10", "PHYS_11"):
                self._kline_mode = mode
                if self._kline_init_mode(mode):
                    r = self._req_kline([0x01, 0x00]) or self._req_kline([0x01, 0x0C]) or self._req_kline([0x21, 0x80], force_phys10=True)
                    if r and r[0] in (0x41, 0x61):
                        l_tag = "+L" if use_l else ""
                        self.protocol = f"J2534 K-Line KWP2000 Pin 7{l_tag} ({mode})"
                        return True
        self._close_channel()
        return False

    # -------------------- PID & Wideband Lambda discovery --------------------
    def _req_service(self, service: List[int], timeout_s: float = 0.25) -> Optional[List[int]]:
        return self._req_obd_can(service, timeout_s) if self._is_can else self._req_kline(service, max(0.30, timeout_s))

    def _discover_pids_and_lambda(self) -> None:
        sup: Set[str] = set()
        got_r00 = False
        for base in (0x00, 0x20, 0x40):
            r = self._req_service([0x01, base], timeout_s=0.35)
            if not r or len(r) < 6 or r[0] != 0x41 or r[1] != base:
                break
            if base == 0x00:
                got_r00 = True
            mask = (r[2] << 24) | (r[3] << 16) | (r[4] << 8) | r[5]
            for bit in range(32):
                if mask & (1 << (31 - bit)):
                    sup.add(f"01{base + bit + 1:02X}")
            if f"01{base + 0x20:02X}" not in sup:
                break

        # Keep ONLY truly supported Mode 01 PIDs (never fake 13 PIDs when 0100 explicitly replied!)
        if got_r00:
            self.supported_pids = [p for p in sorted(PID_CATALOG.keys()) if p in sup]
        else:
            real_pids: List[str] = []
            for cand in ("010C", "0105", "010F", "0106", "0107", "010B", "010E", "0111", "0114", "0104", "0142"):
                if self.read_pid(cand) is not None:
                    real_pids.append(cand)
            self.supported_pids = real_pids

        # PSA Bosch ME7.4.4 KWP2000 Pin 7 (206 CC Non-Mux / Euro-2-3):
        # Live data uses 4-byte single-shot requests `21 <LID> 80 01` on physical address 0x10!
        self.psa_kwp_variant = ""
        self.psa_kwp_groups = []
        self.psa_ecu_id = ""
        if not self._is_can and len(self.supported_pids) <= 4:
            self._probe_psa_me744_kwp()

        # Force-probe wideband Lambda (crucial for MINI R55 N12 MEV17.2 where 0134/LAMSONI may be omitted from bitmap!)
        self.lambda_source = ""
        self.lambda_label = ""
        if self._is_can:
            for pid_hex, pid_int in (("0134", 0x34), ("0124", 0x24)):
                r = self._req_obd_can([0x01, pid_int], timeout_s=0.22)
                if r and len(r) >= 4 and r[0] == 0x41 and r[1] == pid_int:
                    dec = decode_mode01_bytes(pid_int, r[2:])
                    if dec is not None:
                        self.lambda_source = pid_hex
                        self.lambda_label = f"OBD {pid_hex} (large bande)"
                        if pid_hex not in self.supported_pids:
                            self.supported_pids.append(pid_hex)
                        return
            # Try BMW/MINI D-CAN UDS `22 F4 34` / `22 F4 24` then native Bosch MEV17 `22 5A 50` (LAMSONI)
            for tag, did_lo, pid_int in (("uds_f434", 0x34, 0x34), ("uds_f424", 0x24, 0x24)):
                r = self._req_bmw_dcan(0x12, [0x22, 0xF4, did_lo], timeout_s=0.22)
                if r and len(r) >= 7 and r[0] == 0x62 and r[1] == 0xF4 and r[2] == did_lo:
                    dec = decode_mode01_bytes(pid_int, r[3:])
                    if dec is not None:
                        self.lambda_source = tag
                        self.lambda_label = f"UDS 22F4{did_lo:02X} (DME 0x12)"
                        return
            r_lam = self._req_bmw_dcan(0x12, [0x22, 0x5A, 0x50], timeout_s=0.22)
            if r_lam and decode_mev17_lamsoni(r_lam) is not None:
                self.lambda_source = "mev17_5a50"
                self.lambda_label = "MEV17 LAMSONI (22 5A 50)"
                return
            r44 = self._req_obd_can([0x01, 0x44], timeout_s=0.22)
            if r44 and len(r44) >= 4 and r44[0] == 0x41 and r44[1] == 0x44 and decode_mode01_bytes(0x44, r44[2:]):
                self.lambda_source = "0144"
                self.lambda_label = "OBD 0144 (consigne)"
                if "0144" not in self.supported_pids:
                    self.supported_pids.append("0144")

    # -------------------- Unified client API (matches Elm327Client) --------------------
    def read_voltage(self) -> Optional[float]:
        with self._lock:
            if self._be is None or self._dev_id is None:
                return None
            r, mv = self._be.read_vbatt_mv(self._dev_id)
            if r == ERR_SUCCESS and 5000 <= mv <= 19000:
                return round(mv / 1000.0, 2)
            return None

    def read_voltage_atrv(self) -> Optional[float]:
        return self.read_voltage()

    def read_pid(self, pid_hex: str) -> Optional[Tuple[str, object]]:
        try:
            pid_int = int(pid_hex[2:], 16)
        except Exception:
            return None
        r = self._req_service([0x01, pid_int], timeout_s=0.20 if self._is_can else 0.30)
        if r and len(r) >= 3 and r[0] == 0x41 and r[1] == pid_int:
            return decode_mode01_bytes(pid_int, r[2:])
        return None

    def read_lambda_best(self) -> Optional[float]:
        """Fast path to read wideband lambda using the active source discovered at connect."""
        src = self.lambda_source
        if not src:
            return None
        if src in ("0134", "0124", "0144"):
            res = self.read_pid(src)
            return float(res[1]) if res and isinstance(res[1], (int, float)) else None
        if src == "uds_f434":
            r = self._req_bmw_dcan(0x12, [0x22, 0xF4, 0x34], timeout_s=0.18)
            dec = decode_mode01_bytes(0x34, r[3:]) if r and len(r) >= 7 and r[0] == 0x62 else None
            return float(dec[1]) if dec else None
        if src == "uds_f424":
            r = self._req_bmw_dcan(0x12, [0x22, 0xF4, 0x24], timeout_s=0.18)
            dec = decode_mode01_bytes(0x24, r[3:]) if r and len(r) >= 7 and r[0] == 0x62 else None
            return float(dec[1]) if dec else None
        if src == "mev17_5a50":
            r = self._req_bmw_dcan(0x12, [0x22, 0x5A, 0x50], timeout_s=0.18)
            return decode_mev17_lamsoni(r) if r else None
        return None

    def _probe_psa_me744_kwp(self) -> None:
        """Probe PSA Bosch ME7.4.4 read-only `21 Cx 80 01` groups on K-Line physical address 0x10."""
        if self._is_can or not self._kline_mode:
            return
        r80 = self._req_kline([0x21, 0x80], timeout_s=0.38, force_phys10=True)
        if (not r80 or r80[0] != 0x61) and self._kline_mode == "FUNC_33":
            # Re-init fast KWP directly on physical ECU address 0x10 (81 10 F1 81)
            if self._kline_init_mode("PHYS_10"):
                self._kline_mode = "PHYS_10"
                self.protocol = self.protocol.replace("FUNC_33", "PHYS_10")
                r80 = self._req_kline([0x21, 0x80], timeout_s=0.38, force_phys10=True)
            else:
                self._kline_init_mode("FUNC_33")
                return
        supplier = ""
        if r80 and r80[0] == 0x61:
            self.psa_ecu_id = decode_psa_2180_id(r80)
            supplier = detect_psa_ecu_supplier(r80)

        c0 = self._req_kline([0x21, 0xC0, 0x80, 0x01], timeout_s=0.42, force_phys10=True)
        var = detect_psa_me744_variant(0xC0, c0, supplier=supplier) if c0 else None
        groups: List[int] = []
        if var == "classic":
            for lid in PSA_ME744_CLASSIC_GROUPS:
                r = c0 if lid == 0xC0 else self._req_kline([0x21, lid, 0x80, 0x01], timeout_s=0.40, force_phys10=True)
                if r and decode_psa_me744_group(lid, r, variant="classic"):
                    groups.append(lid)
        elif var == "ext":
            for lid in PSA_ME744_EXT_GROUPS:
                r = c0 if lid == 0xC0 else self._req_kline([0x21, lid, 0x80, 0x01], timeout_s=0.40, force_phys10=True)
                if r and decode_psa_me744_group(lid, r, variant="ext"):
                    groups.append(lid)
        elif var == "iaw48p2":
            for lid in PSA_IAW48P2_GROUPS:
                r = c0 if lid == 0xC0 else self._req_kline([0x21, lid, 0x80, 0x01], timeout_s=0.40, force_phys10=True)
                if r and decode_psa_me744_group(lid, r, variant="iaw48p2"):
                    groups.append(lid)
        else:
            for lid in (0xC4, 0xC2, 0xC1):
                r = self._req_kline([0x21, lid, 0x80, 0x01], timeout_s=0.40, force_phys10=True)
                v_hit = detect_psa_me744_variant(lid, r, supplier=supplier) if r else None
                if v_hit and decode_psa_me744_group(lid, r, variant=v_hit):
                    var = var or v_hit
                    groups.append(lid)

        if groups and var:
            self.psa_kwp_variant = var
            self.psa_kwp_groups = groups

    def read_psa_kwp_groups(self, cycle: int = 0) -> Dict[str, object]:
        """Poll ROM-verified PSA ME7.4.4 `21 <LID> 80 01` telemetry group(s) on K-Line physical 0x10."""
        if self._is_can or not self._kline_mode or not self.psa_kwp_groups or not self.psa_kwp_variant:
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
            r = self._req_kline([0x21, lid, 0x80, 0x01], timeout_s=0.38, force_phys10=True)
            if r:
                dec = decode_psa_me744_group(lid, r, variant=self.psa_kwp_variant)
                if dec:
                    out.update(dec)
        return out

    def read_psa_21a0_fallback(self) -> Dict[str, object]:
        # Deprecated: 21 A0 on ME7.4.4 is vehicle telecoding config, never live sensors.
        return {}

    def read_dtcs(self) -> Tuple[List[str], List[str]]:
        r03 = self._req_service([0x03], timeout_s=0.8)
        r07 = self._req_service([0x07], timeout_s=0.8)
        s03 = "".join(f"{b:02X}" for b in r03) if r03 else ""
        s07 = "".join(f"{b:02X}" for b in r07) if r07 else ""
        st, pd = decode_dtc_response(s03, "43"), decode_dtc_response(s07, "47")
        if not st and not pd and not self._is_can and self._kline_mode:
            r17 = self._req_kline([0x17, 0xFF, 0x00], timeout_s=0.7, force_phys10=True)
            if r17 and r17[0] == 0x57:
                return decode_kwp_17_dtcs(r17)
        return st, pd

    def run_raw_diagnostic_scan(self) -> str:
        """Read-only raw hex probe (Mode 01 + UDS Lambda or PSA KWP2000 21 Cx 80 01). Never queries VIN."""
        lines = [
            f"Adaptateur : {self.adapter_id}",
            f"Protocole  : {self.protocol}",
            f"PIDs OBD   : {', '.join(self.supported_pids) if self.supported_pids else 'aucun'}",
        ]
        vb = self.read_voltage()
        if vb is not None:
            lines.append(f"Batterie   : {vb:.2f} V")
        if self.psa_ecu_id:
            lines.append(f"ID PSA     : {self.psa_ecu_id}")
        if self.psa_kwp_groups:
            gs = ", ".join(f"21{g:02X}" for g in self.psa_kwp_groups)
            lines.append(f"PSA ME7.4.4: variante {self.psa_kwp_variant} ({gs})")
        if self.lambda_label:
            lines.append(f"Lambda     : {self.lambda_label}")

        lines.append("\n--- Mode 01 (OBD-II standard) ---")
        for pid in (0x00, 0x20, 0x40, 0x01, 0x05, 0x06, 0x07, 0x0B, 0x0C, 0x0E, 0x0F, 0x11, 0x14, 0x34, 0x24, 0x42):
            r = self._req_service([0x01, pid], timeout_s=0.30)
            hx = " ".join(f"{b:02X}" for b in r) if r else "(pas de reponse)"
            lines.append(f"  01 {pid:02X}      -> {hx}")

        if self._is_can:
            lines.append("\n--- BMW / MINI D-CAN UDS (0x6F1 -> 0x612) ---")
            for lbl, svc in (("22 F4 34", [0x22, 0xF4, 0x34]), ("22 F4 24", [0x22, 0xF4, 0x24]), ("22 5A 50", [0x22, 0x5A, 0x50])):
                r = self._req_bmw_dcan(0x12, svc, timeout_s=0.25)
                hx = " ".join(f"{b:02X}" for b in r) if r else "(pas de reponse)"
                lines.append(f"  {lbl:10s} -> {hx}")
        else:
            lines.append("\n--- KWP2000 PSA phys 0x10 ---")
            for lbl, svc in (
                ("21 80", [0x21, 0x80]),
                ("21 8A", [0x21, 0x8A]),
                ("21 B1", [0x21, 0xB1]),
                ("21 FE", [0x21, 0xFE]),
                ("17 FF 00", [0x17, 0xFF, 0x00]),
            ):
                r = self._req_kline(svc, timeout_s=0.38, force_phys10=True)
                hx = " ".join(f"{b:02X}" for b in r) if r else "(pas de reponse)"
                n = len(r) if r else 0
                lines.append(f"  {lbl:12s} -> {hx} ({n} B)")
            lines.append("\n--- PSA ME7.4.4 groupes live (21 Cx 80 01) ---")
            for lid in range(0xC0, 0xCA):
                r = self._req_kline([0x21, lid, 0x80, 0x01], timeout_s=0.40, force_phys10=True)
                hx = " ".join(f"{b:02X}" for b in r) if r else "(pas de reponse)"
                n = len(r) if r else 0
                dec = decode_psa_me744_group(lid, r, variant=self.psa_kwp_variant or "auto") if r else {}
                note = f"  => {dec}" if dec else ""
                lines.append(f"  21 {lid:02X} 80 01  -> {hx} ({n} B){note}")
        return "\n".join(lines)

    def read_misfires_mode06(self) -> Dict[str, object]:
        if not self._is_can:
            return {"supported": False, "cylinders": {}}
        cyls: Dict[str, int] = {}
        for idx, mid in enumerate((0xA2, 0xA3, 0xA4, 0xA5), 1):
            r = self._req_obd_can([0x06, mid], timeout_s=0.28)
            if not r:
                continue
            hx = "".join(f"{b:02X}" for b in r)
            m = re.search(rf"46{mid:02X}(?:0B|0C)[0-9A-F]{{2}}([0-9A-F]{{4}})", hx)
            if m:
                cyls[str(idx)] = int(m.group(1), 16)
        return {"supported": bool(cyls), "cylinders": cyls}
