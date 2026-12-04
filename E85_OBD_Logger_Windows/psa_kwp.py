"""Read-only PSA Bosch ME7.4.4 KWP2000 telemetry decoders (ISO 14230-3 pin 7, phys 0x10).

Exact request format & byte layouts verified against official Bosch ME7.4.4 PSA TU5JP4
firmware (`15Tb00000sw.hex`) and ASAP2 DAMOS (`15Tb00000sw.a2l`):

- Live parameter groups use a **4-byte** Service `0x21` request (NOT 2 bytes!):
      TX: `21 <LID> 80 01`   (physical target 0x10, tester 0xF1 -> `84 10 F1 21 Cx 80 01`)
      RX: `61 FF <data...>`  (0xFF marks final single-shot frame when count byte == 0x01;
                              intermediate frames carry `61 <LID>` when count > 0x01)
  Sending only 2 bytes (`21 C0`) triggers `7F 21 12` (subFunctionNotSupported).

- Two distinct ME7.4.4 response families exist (disjoint lengths, selected via `B_bgrdlien`):
  1. **Classic** (`B_bgrdlien = 0`, 2000-2001 PSA 2000 / 206 Non-Mux):
     * `21 C0 80 01` (21 B): nmot, ub, wub, rl, ti, B_sa, wped_can, wdkba, udkp1, tmot, tmotlin, tans, tanslin, ps_w>>8
     * `21 C1 80 01` (17 B): nmot, ub, wub, rl, zwout+128, dwell, tmot, tmotlin, tans, tanslin
     * `21 C2 80 01` (15 B): nmot, ub, tmot, B_sbbvk, B_sbbhk, usvk, ushk, B_lr, B_lrhk
     * `21 C4 80 01` (25 B): nmot, ub, wub, zwout+128, rl, ti, B_sa, state, tmot, tans, ps_w>>8, vfzg
  2. **Extended** (`B_bgrdlien = 1`, later PSA 2000 MUX):
     * `21 C0 80 01` (40 B): ti_ev0..3, usvkjsa, ushkjsa, B_lr, **fr_w (STFT)**
     * `21 C1 80 01` (16 B): **zwout** (1 deg/bit - 96)
     * `21 C4 80 01` (23 B): **nmot_w>>2**, wped_can
     * `21 C5 80 01` (20 B): **tanslin** (1 C/bit - 48), **tmotlin** (1 C/bit - 48)
     * `21 C6 80 01` (44 B): **rl_w**, **ml_w** (kg/h -> g/s)
     * `21 C7 80 01` (32 B): **fra_w (LTFT)**

- Note on `21 A0`: `21 A0` (26 B, `61 A0 ...`) returns RAM telecoding/configuration flags
  (`fpo`, `pcpo`, `bvpo`, `capo`, `cipo` at 0xF0CBE), NOT live engine sensors. It must NEVER
  be decoded as coolant temp / air temp / fuel trims.

- Privacy: strictly read-only telemetry & DTC (`17 FF 00`). Never queries VIN (`09 02`).
"""

from typing import Dict, List, Optional, Tuple

PSA_ME744_CLASSIC_GROUPS: Tuple[int, ...] = (0xC4, 0xC2, 0xC0)
PSA_ME744_EXT_GROUPS: Tuple[int, ...] = (0xC0, 0xC4, 0xC5, 0xC1, 0xC6, 0xC7)
PSA_IAW48P2_GROUPS: Tuple[int, ...] = (0xC0, 0xC1, 0xC2)


def detect_psa_ecu_supplier(resp_2180: List[int]) -> str:
    """Identify PSA KWP2000 supplier code from `21 80` byte 8 (`0x03`=Bosch, `0x02`=Magneti Marelli)."""
    if not resp_2180 or len(resp_2180) < 9 or resp_2180[0] != 0x61 or resp_2180[1] != 0x80:
        return ""
    code = resp_2180[8]
    if code == 0x03:
        return "bosch"
    if code == 0x02:
        return "marelli"
    return ""


def _u16_be(buf: List[int], idx: int) -> int:
    return ((buf[idx] & 0xFF) << 8) | (buf[idx + 1] & 0xFF)


def _in_range(val: float, lo: float, hi: float) -> bool:
    return lo <= val <= hi


def detect_psa_me744_variant(lid: int, resp: List[int], supplier: str = "") -> Optional[str]:
    """Identify `'classic'` (ME7.4.4), `'ext'` (ME7.4.4 MUX) or `'iaw48p2'` (Marelli EW10J4) from `61 FF/<LID>`."""
    if not resp or len(resp) < 6 or resp[0] != 0x61 or resp[1] not in (0xFF, lid):
        return None
    n = len(resp)
    if supplier == "marelli":
        if (lid == 0xC0 and n == 20) or (lid == 0xC1 and n == 17) or (lid == 0xC2 and n == 15) or (lid == 0xC4 and n == 25):
            return "iaw48p2"
        return None
    if lid == 0xC0:
        if n == 40:
            return "ext"
        if n == 20 and supplier != "bosch":
            return "iaw48p2"
        if 17 <= n <= 23:
            return "classic"
    elif lid == 0xC4:
        if 24 <= n <= 26:
            return "classic"
        if n == 23:
            return "ext"
    elif lid == 0xC2 and 14 <= n <= 16:
        return "classic"
    elif lid == 0xC1:
        if n == 17:
            return "classic"
        if n == 16:
            return "ext"
    elif lid == 0xC5:
        if n == 15:
            return "classic"
        if n == 20:
            return "ext"
    elif lid == 0xC6 and n == 44:
        return "ext"
    elif lid == 0xC7 and n == 32:
        return "ext"
    return None


def decode_psa_me744_group(lid: int, resp: List[int], variant: str = "auto", supplier: str = "") -> Dict[str, object]:
    """Decode one single-shot PSA KWP2000 `21 <LID> 80 01` response (`61 FF ...` or `61 <LID> ...`).

    Supports:
    - Bosch ME7.4.4 `classic` (`B_bgrdlien=0`, TU5JP4 Non-Mux 2000-2001)
    - Bosch ME7.4.4 `ext` (`B_bgrdlien=1`, later MUX with STFT `fr_w` / LTFT `fra_w`)
    - Magneti Marelli IAW 48P2 `iaw48p2` (EW10J4 non-EOBD fallback, verified against `Carto_2l_cc_0.bin` MC68376)

    Returns `{}` for invalid headers, unknown lengths, `21 A0` telecoding frames, or implausible data.
    """
    if not resp or len(resp) < 6 or resp[0] != 0x61 or resp[1] not in (0xFF, lid):
        return {}
    if lid == 0xA0:
        # 21 A0 is the 24-byte vehicle telecoding table (fpo/pcpo/bvpo/capo/cipo), never live sensors.
        return {}

    var = variant if variant in ("classic", "ext", "iaw48p2") else detect_psa_me744_variant(lid, resp, supplier=supplier)
    if not var:
        return {}

    n = len(resp)
    out: Dict[str, object] = {}

    if var == "classic":
        if lid == 0xC4 and n >= 21:
            # 0x29AA6: resp[2]=nmot, [3]=ub, [5]=zwout+0x80, [6]=rl, [10]=tmot, [11]=tans, [14]=ps_w>>8, [20]=vfzg
            rpm = round(resp[2] * 40.0, 1)
            vb = round(resp[3] * 0.1104, 2)
            spark = round((resp[5] - 128) * 0.75, 1)
            load = round(resp[6] * 0.75, 1)
            clt = round(resp[10] * 0.75 - 48.0, 1)
            iat = round(resp[11] * 0.75 - 48.0, 1)
            mp = round(float(resp[14]), 1)
            spd = round(resp[20] * 1.25, 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(vb, 6.0, 18.0):
                out["vbat_v"] = vb
            if _in_range(spark, -45.0, 75.0):
                out["spark_deg"] = spark
            if _in_range(load, 0.0, 195.0):
                out["load_pct"] = load
            if _in_range(clt, -45.0, 140.0):
                out["clt_c"] = clt
            if _in_range(iat, -45.0, 120.0):
                out["iat_c"] = iat
            if _in_range(mp, 5.0, 255.0):
                out["map_kpa"] = mp
            if _in_range(spd, 0.0, 280.0):
                out["speed_kmh"] = spd
            return out

        if lid == 0xC0 and n >= 16:
            # 0x2982A: resp[2]=nmot, [3]=ub, [5]=rl, [8]=wped_can, [9]=((5*wdkba)//14)+128,
            #          [11]=tmot, [13]=tans, [15]=ps_w>>8
            rpm = round(resp[2] * 40.0, 1)
            vb = round(resp[3] * 0.1104, 2)
            load = round(resp[5] * 0.75, 1)
            clt = round(resp[11] * 0.75 - 48.0, 1)
            iat = round(resp[13] * 0.75 - 48.0, 1)
            mp = round(float(resp[15]), 1)
            if resp[9] >= 128:
                tps = round(max(0.0, min(100.0, (resp[9] - 128) * (14.0 / 5.0) * (100.0 / 255.0))), 1)
                out["tps_pct"] = tps
            elif resp[8] <= 200:
                out["tps_pct"] = round(resp[8] * 0.5, 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(vb, 6.0, 18.0):
                out["vbat_v"] = vb
            if _in_range(load, 0.0, 195.0):
                out["load_pct"] = load
            if _in_range(clt, -45.0, 140.0):
                out["clt_c"] = clt
            if _in_range(iat, -45.0, 120.0):
                out["iat_c"] = iat
            if _in_range(mp, 5.0, 255.0):
                out["map_kpa"] = mp
            return out

        if lid == 0xC2 and n >= 14:
            # 0x29956: resp[2]=nmot, [3]=ub, [4]=tmot, [9]=usvk (spg_ub_q0p0052_o0p2), [13]=B_lr
            rpm = round(resp[2] * 40.0, 1)
            vb = round(resp[3] * 0.1104, 2)
            clt = round(resp[4] * 0.75 - 48.0, 1)
            o2 = round((1.33 * resp[9] - 51.0) / 255.0, 3)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(vb, 6.0, 18.0):
                out["vbat_v"] = vb
            if _in_range(clt, -45.0, 140.0):
                out["clt_c"] = clt
            if _in_range(o2, -0.25, 1.25):
                out["o2_v"] = max(0.0, o2)
            if resp[13] in (0, 1):
                out["fuel_loop"] = "CL" if resp[13] == 1 else "OL"
            return out

        if lid == 0xC1 and n >= 16:
            # 0x298DE: resp[2]=nmot, [3]=ub, [5]=rl, [6]=zwout+0x80, [13]=tmot, [15]=tans
            rpm = round(resp[2] * 40.0, 1)
            vb = round(resp[3] * 0.1104, 2)
            load = round(resp[5] * 0.75, 1)
            spark = round((resp[6] - 128) * 0.75, 1)
            clt = round(resp[13] * 0.75 - 48.0, 1)
            iat = round(resp[15] * 0.75 - 48.0, 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(vb, 6.0, 18.0):
                out["vbat_v"] = vb
            if _in_range(load, 0.0, 195.0):
                out["load_pct"] = load
            if _in_range(spark, -45.0, 75.0):
                out["spark_deg"] = spark
            if _in_range(clt, -45.0, 140.0):
                out["clt_c"] = clt
            if _in_range(iat, -45.0, 120.0):
                out["iat_c"] = iat
            return out

        if lid == 0xC5 and n >= 7:
            # 0x29B90: resp[2]=nmot, [3]=ub, [4]=rl, [5]=tmot, [6]=tans
            clt = round(resp[5] * 0.75 - 48.0, 1)
            iat = round(resp[6] * 0.75 - 48.0, 1)
            if _in_range(clt, -45.0, 140.0):
                out["clt_c"] = clt
            if _in_range(iat, -45.0, 120.0):
                out["iat_c"] = iat
            return out

    elif var == "ext":
        if lid == 0xC0 and n == 40:
            # 0x45928: [14]=usvkjsa*0.005 V, [18]=B_lr, [30:32]=u16_be STFT (1000 = 0.0%, 0.1%/bit)
            o2 = round(resp[14] * 0.005, 3)
            if _in_range(o2, 0.0, 1.30):
                out["o2_v"] = o2
            if resp[18] in (0, 1):
                out["fuel_loop"] = "CL" if resp[18] == 1 else "OL"
            raw_fr = _u16_be(resp, 30)
            if raw_fr != 0xFFFF:
                stft = round((raw_fr - 1000) / 10.0, 2)
                if _in_range(stft, -60.0, 60.0):
                    out["stft_pct"] = stft
            return out

        if lid == 0xC1 and n == 16:
            # 0x45BF6: [5] = zwout (1 deg/bit - 96)
            spark = round(float(resp[5] - 96), 1)
            if _in_range(spark, -45.0, 75.0):
                out["spark_deg"] = spark
            return out

        if lid == 0xC4 and n == 23:
            # 0x45CB2: [2:4] = nmot_w >> 2 (1 rpm/bit), [9] = wped_can * 0.5 %
            rpm = float(_u16_be(resp, 2))
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if resp[9] <= 200:
                out["tps_pct"] = round(resp[9] * 0.5, 1)
            return out

        if lid == 0xC5 and n == 20:
            # 0x45EAC: [2] = tanslin (1 C/bit - 48), [3] = tmotlin (1 C/bit - 48)
            iat = round(float(resp[2] - 48), 1)
            clt = round(float(resp[3] - 48), 1)
            if _in_range(iat, -45.0, 120.0):
                out["iat_c"] = iat
            if _in_range(clt, -45.0, 140.0):
                out["clt_c"] = clt
            return out

        if lid == 0xC6 and n == 44:
            # 0x4602E: [6:8] = rl_w * 0.75 / 32 %, [8:10] = ml_w * 0.1 kg/h
            rl = round(_u16_be(resp, 6) * 0.75 / 32.0, 1)
            ml_gs = round(_u16_be(resp, 8) * 0.1 / 3.6, 2)
            if _in_range(rl, 0.0, 195.0):
                out["load_pct"] = rl
            if _in_range(ml_gs, 0.0, 350.0):
                out["maf_gs"] = ml_gs
            return out

        if lid == 0xC7 and n == 32:
            # 0x46484: [30:32] = u16_be LTFT fra_w (1000 = 0.0%, 0.1%/bit)
            raw_fra = _u16_be(resp, 30)
            if raw_fra != 0xFFFF:
                ltft = round((raw_fra - 1000) / 10.0, 2)
                if _in_range(ltft, -60.0, 60.0):
                    out["ltft_pct"] = ltft
            return out

    elif var == "iaw48p2":
        # Magneti Marelli IAW 48P2.38 (MC68376, EW10J4) — strictly verified against Mode 01 at 0x2D876..0x2DD68.
        # Note: EOBD IAW 48P2.38 already exposes 18 Mode 01 PIDs (BE 3E F8 11, incl. STFT/LTFT/O2); this is only
        # used as fallback on non-EOBD variants where Mode 01 reports <= 4 PIDs.
        if lid == 0xC0 and n == 20:
            # 0x0A1E4: [2]=(rpm*255)//8192, [10]=tps(0111), [12]=clt(0105, -40C), [14]=iat(010F, -40C), [15]=(mbar*255)//4000
            rpm = round(resp[2] * 8192.0 / 255.0, 1)
            tps = round(resp[10] * 100.0 / 255.0, 1)
            clt = round(float(resp[12] - 40), 1)
            iat = round(float(resp[14] - 40), 1)
            mp = round(resp[15] * 400.0 / 255.0, 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(tps, 0.0, 100.0):
                out["tps_pct"] = tps
            if _in_range(clt, -40.0, 140.0):
                out["clt_c"] = clt
            if _in_range(iat, -40.0, 120.0):
                out["iat_c"] = iat
            if _in_range(mp, 5.0, 260.0):
                out["map_kpa"] = mp
            return out

        if lid == 0xC1 and n == 17:
            # 0x0A33E: [2]=rpm, [6]=((spark+30)*100)//35, [14]=clt(-40C), [16]=iat(-40C)
            rpm = round(resp[2] * 8192.0 / 255.0, 1)
            spark = round(resp[6] * 0.35 - 30.0, 1)
            clt = round(float(resp[14] - 40), 1)
            iat = round(float(resp[16] - 40), 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(spark, -35.0, 65.0):
                out["spark_deg"] = spark
            if _in_range(clt, -40.0, 140.0):
                out["clt_c"] = clt
            if _in_range(iat, -40.0, 120.0):
                out["iat_c"] = iat
            return out

        if lid == 0xC2 and n == 15:
            # 0x0A442: [2]=rpm, [13]=fuel_loop (1 if state in (3,6,8) else 0)
            rpm = round(resp[2] * 8192.0 / 255.0, 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if resp[13] in (0, 1):
                out["fuel_loop"] = "CL" if resp[13] == 1 else "OL"
            return out

        if lid == 0xC4 and n == 25:
            # 0x0A6A8: [2]=rpm, [5]=((spark+30)*100)//35, [14]=(mbar*255)//4000
            rpm = round(resp[2] * 8192.0 / 255.0, 1)
            spark = round(resp[5] * 0.35 - 30.0, 1)
            mp = round(resp[14] * 400.0 / 255.0, 1)
            if _in_range(rpm, 0.0, 9000.0):
                out["rpm"] = rpm
            if _in_range(spark, -35.0, 65.0):
                out["spark_deg"] = spark
            if _in_range(mp, 5.0, 260.0):
                out["map_kpa"] = mp
            return out

    return {}


def decode_psa_2180_id(resp: List[int]) -> str:
    """Format PSA KWP2000 `21 80` (`61 80 <HW 5B BCD> .. <SW 5B BCD>`) identification (no VIN)."""
    if not resp or len(resp) < 14 or resp[0] != 0x61 or resp[1] != 0x80:
        return ""
    hw = "".join(f"{b:02X}" for b in resp[2:7])
    sw = "".join(f"{b:02X}" for b in resp[9:14])
    if hw.startswith("96") and sw.startswith("96"):
        return f"PSA HW {hw} / SW {sw}"
    return f"PSA ID {hw}"


def decode_kwp_17_dtcs(resp: List[int]) -> Tuple[List[str], List[str]]:
    """Decode ISO 14230-3 / PSA KWP2000 `17 FF 00` (`57 <cnt> <hi> <lo> <status> ...`) into `(stored, pending)`."""
    if not resp or len(resp) < 2 or resp[0] != 0x57:
        return ([], [])
    cnt = resp[1]
    if cnt == 0 or len(resp) < 2 + cnt * 3:
        # Also tolerate truncated responses by scanning complete triplets
        if cnt == 0:
            return ([], [])
    prefixes = ("P", "C", "B", "U")
    stored: List[str] = []
    pending: List[str] = []
    max_triplets = min(cnt, (len(resp) - 2) // 3, 30)
    for i in range(max_triplets):
        off = 2 + i * 3
        b1, b2, st = resp[off], resp[off + 1], resp[off + 2]
        if b1 == 0 and b2 == 0:
            continue
        code = f"{prefixes[(b1 >> 6) & 3]}{(b1 >> 4) & 3}{b1 & 0xF:X}{(b2 >> 4) & 0xF:X}{b2 & 0xF:X}"
        # Status bit 0x20/0x60/0xE0 = confirmed/present; temporary/intermittent goes to pending if distinct
        if (st & 0x20) or (st & 0x80) or st == 0xFF or st == 0x00:
            if code not in stored:
                stored.append(code)
        else:
            if code not in pending and code not in stored:
                pending.append(code)
    return (stored, pending)


def parse_hex_bytes(hex_str: str) -> List[int]:
    """Convert cleaned uppercase hex string into byte list (ignoring trailing odd nibble)."""
    if not hex_str:
        return []
    n = (len(hex_str) // 2) * 2
    out: List[int] = []
    for i in range(0, n, 2):
        try:
            out.append(int(hex_str[i : i + 2], 16))
        except ValueError:
            return out
    return out
