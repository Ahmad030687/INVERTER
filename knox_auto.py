"""
KNOX HYBRID AUTO SCHEDULER — Production Safe Version (Final)
=============================================================
Windows (PKT, UTC+5):
  * Night   (11:30 PM – 07:29 AM): Force SUB (WAPDA)
  * Morning (07:30 AM – 01:59 PM): SOC-based
      - SOC < 42%  → SUB (Solar + WAPDA)
      - SOC ≥ 42%  → SBU (Solar + Battery)
  * Afternoon/Evening: Hold current mode

Safety rules:
  - NEVER send command if current mode is unknown (unreadable from cloud)
  - NEVER retry command API (prevents double-switch)
  - Exponential backoff on read failures
  - Skip command if already in target mode (zero unnecessary API hits)
  - Strict SOC parsing (excludes Ah/capacity/config fields)
  - All responses validated before use
"""

import hashlib
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen

# ============ CONFIG ============
DESS_BASE = "https://web.dessmonitor.com/public/"
COMPANY_KEYS = ["bnrl_frRFjEz8Mkn", ""]
PKT = timezone(timedelta(hours=5))

KEY_SUB = "0"   # Solar → Utility → Battery
KEY_SBU = "1"   # Solar → Battery → Utility

SOC_THRESHOLD = 42.0
READ_RETRIES = 3
READ_TIMEOUT = 20
CMD_TIMEOUT = 30


# ============ LOGGING ============
def log(msg: str):
    ts = datetime.now(PKT).strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def log_err(msg: str):
    ts = datetime.now(PKT).strftime("%H:%M:%S")
    print(f"[{ts}] [ERROR] {msg}", file=sys.stderr, flush=True)


# ============ CRYPTO ============
def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


# ============ HTTP ============
def dess_get(
    query: str,
    token: str = None,
    secret: str = None,
    password: str = None,
    retries: int = READ_RETRIES,
    timeout: int = READ_TIMEOUT,
) -> dict:
    """
    DESS API GET request.
    - READ ops: retries with exponential backoff (2s, 4s, 8s)
    - COMMAND ops: caller MUST pass retries=1 (no retry)
    """
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            salt = str(int(time.time() * 1000))
            if token and secret:
                raw = f"{salt}{secret}{token}{query}"
                url = f"{DESS_BASE}?sign={sha1(raw)}&salt={salt}&token={token}{query}"
            elif password:
                p_hash = sha1(password)
                raw = f"{salt}{p_hash}{query}"
                url = f"{DESS_BASE}?sign={sha1(raw)}&salt={salt}{query}"
            else:
                raise ValueError("No auth credentials provided")

            req = Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Accept": "application/json",
            })

            with urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                if not body:
                    raise ValueError("Empty response body")
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError(f"Non-dict response: {type(data).__name__}")
                return data

        except Exception as e:
            last_err = e
            log(f"  ↳ [Retry {attempt}/{retries}] {type(e).__name__}: {e}")
            if attempt < retries:
                wait = 2 ** attempt  # 2s, 4s, 8s
                log(f"  ↳ Waiting {wait}s before next attempt...")
                time.sleep(wait)

    raise last_err if last_err else RuntimeError("dess_get failed with no error")


# ============ AUTH ============
def login(user: str, password: str):
    """Authenticate with DESS cloud. Tries both company keys."""
    last_err = None
    for ck in COMPANY_KEYS:
        try:
            q = f"&action=authSource&usr={quote(user)}&source=1&company-key={ck}"
            res = dess_get(q, password=password, retries=2, timeout=READ_TIMEOUT)

            if isinstance(res, dict) and res.get("err") == 0:
                dat = res.get("dat")
                if isinstance(dat, dict) and dat.get("token") and dat.get("secret"):
                    log(f"✓ Login successful (company-key: {'*' if ck else 'empty'})")
                    return dat["token"], dat["secret"]
            log(f"  ↳ Login attempt failed (company-key: {'*' if ck else 'empty'}): "
                f"{res.get('desc', res.get('err')) if isinstance(res, dict) else res}")
        except Exception as e:
            last_err = e
            log(f"  ↳ Login error: {e}")

    raise RuntimeError(
        f"Login failed for all company keys. "
        f"Check KNOX_USER / KNOX_PASS. Last error: {last_err}"
    )


# ============ DEVICE DISCOVERY ============
def get_device(token: str, secret: str) -> dict:
    """Discover first active inverter for the account."""
    plants = dess_get("&action=webQueryPlants&source=1", token=token, secret=secret,
                      retries=2, timeout=READ_TIMEOUT)

    if not isinstance(plants, dict) or plants.get("err") != 0:
        raise RuntimeError(f"Failed to fetch plants: {plants}")

    plant_list = plants.get("dat", {}).get("plant", [])
    if not plant_list or not isinstance(plant_list, list):
        raise RuntimeError(f"No plant found in account: {plants}")

    pid = plant_list[0].get("pid")
    if not pid:
        raise RuntimeError(f"Plant missing pid: {plant_list[0]}")

    devs = dess_get(f"&action=webQueryDeviceEs&source=1&pid={pid}",
                    token=token, secret=secret, retries=2, timeout=READ_TIMEOUT)

    if not isinstance(devs, dict) or devs.get("err") != 0:
        raise RuntimeError(f"Failed to fetch devices: {devs}")

    device_list = devs.get("dat", {}).get("device", [])
    if not isinstance(device_list, list):
        raise RuntimeError(f"Unexpected device list format: {devs}")

    for d in device_list:
        if isinstance(d, dict) and d.get("devcode"):
            dev = {
                "pn": d.get("pn", ""),
                "sn": d.get("sn", ""),
                "devcode": d["devcode"],
                "devaddr": d.get("devaddr", ""),
            }
            if not all(dev.values()):
                log(f"  ↳ Warning: device has missing fields: {dev}")
            log(f"✓ Device found: SN={dev['sn']} devcode={dev['devcode']}")
            return dev

    raise RuntimeError("No active inverter found in account")


# ============ LIVE STATUS PARSERS ============
def parse_soc_from_pars(pars: dict):
    """Extract SOC (%) from DESS pars structure. Strict: skips Ah/capacity/config."""
    if not isinstance(pars, dict):
        return None

    for _, section in pars.items():
        if not isinstance(section, list):
            continue

        for p in section:
            if not isinstance(p, dict):
                continue

            pid_str = str(p.get("id", "")).lower()
            par_str = str(p.get("par", "")).lower()
            unit_str = str(p.get("unit", "")).strip().lower()
            val_str = str(p.get("val", "")).strip()

            # Skip config/Ah fields
            if pid_str.startswith("bse_"):
                continue
            if "ah" in unit_str or "ah" in val_str.lower():
                continue
            if any(bad in f"{par_str} {pid_str}" for bad in
                   ("cutoff", "back", "max", "rated", "design", "capacity")):
                # Exception: "battery capacity" as % IS sometimes SOC
                if not ("capacity" in par_str and ("%" in unit_str or "%" in val_str)):
                    continue

            # Strict SOC match
            is_soc = (
                "soc" in par_str
                or "soc" in pid_str
                or "battery percentage" in par_str
            )
            if not is_soc:
                continue

            try:
                num = float(val_str.replace("%", "").strip())
            except ValueError:
                continue

            if 1.0 <= num <= 100.0:
                log(f"  ↳ SOC found: {par_str} = {num}%")
                return num

    return None


def parse_mode_from_pars(pars: dict):
    """Extract output source priority (SBU/SUB) from DESS pars structure."""
    if not isinstance(pars, dict):
        return None

    for _, section in pars.items():
        if not isinstance(section, list):
            continue

        for p in section:
            if not isinstance(p, dict):
                continue

            pid_str = str(p.get("id", "")).lower()
            par_str = str(p.get("par", "")).lower()
            val_str = str(p.get("val", "")).strip()

            if "bse_output_source_priority" in pid_str or "output source priority" in par_str:
                v_up = val_str.upper()
                if "SBU" in v_up or "BATTERY-UTILITY" in v_up or v_up == "1":
                    log(f"  ↳ Mode found: {par_str} = {val_str} → SBU")
                    return "SBU"
                elif "SUB" in v_up or "UTILITY-BATTERY" in v_up or v_up == "0":
                    log(f"  ↳ Mode found: {par_str} = {val_str} → SUB")
                    return "SUB"

    return None


def get_live_status(token: str, secret: str, dev: dict):
    """Fetch SOC and current mode. Returns (soc, mode) — either may be None."""
    qs = (
        f"source=1&devcode={quote(str(dev['devcode']))}"
        f"&pn={quote(str(dev['pn']))}"
        f"&devaddr={quote(str(dev['devaddr']))}"
        f"&sn={quote(str(dev['sn']))}"
        f"&i18n=en_US"
    )

    soc = None
    current_mode = None

    # Attempt 1: querySPDeviceLastData — usually has SOC
    try:
        res = dess_get(f"&action=querySPDeviceLastData&{qs}",
                       token=token, secret=secret, retries=2, timeout=READ_TIMEOUT)
        if isinstance(res, dict) and res.get("err") == 0:
            soc = parse_soc_from_pars(res.get("dat", {}).get("pars", {}))
        else:
            err = res.get("err") if isinstance(res, dict) else "N/A"
            log(f"  ↳ LastData returned err={err}")
    except Exception as e:
        log(f"  ↳ LastData timeout/error: {e}")

    # Attempt 2: queryDeviceParsEs — has settings including mode
    try:
        res2 = dess_get(f"&action=queryDeviceParsEs&{qs}",
                        token=token, secret=secret, retries=1, timeout=15)
        if isinstance(res2, dict) and res2.get("err") == 0:
            pars2 = res2.get("dat", {}).get("pars", {})
            current_mode = parse_mode_from_pars(pars2)
            if soc is None:
                soc = parse_soc_from_pars(pars2)
    except Exception as e:
        log(f"  ↳ DeviceParsEs skipped: {e}")

    return soc, current_mode


# ============ COMMAND (NEVER RETRY) ============
def set_inverter_mode(token: str, secret: str, dev: dict, val: str, label: str) -> bool:
    """
    Send mode change command to inverter.
    retries=1 — NEVER retry commands (double-switch danger).
    """
    q = (
        f"&action=ctrlDevice&source=1"
        f"&pn={quote(str(dev['pn']))}"
        f"&devcode={quote(str(dev['devcode']))}"
        f"&devaddr={quote(str(dev['devaddr']))}"
        f"&sn={quote(str(dev['sn']))}"
        f"&id=bse_output_source_priority&val={val}&i18n=en_US"
    )

    log(f"  ↳ Sending command: {label} (val={val})...")

    try:
        res = dess_get(q, token=token, secret=secret, retries=1, timeout=CMD_TIMEOUT)
    except Exception as e:
        log_err(f"Command network error for {label}: {e}")
        return False

    if isinstance(res, dict) and res.get("err") == 0:
        log(f"✓ Command accepted: {label} active")
        return True

    desc = res.get("desc", "no description") if isinstance(res, dict) else "non-dict response"
    log_err(f"Command rejected for {label}: {desc} | raw={res}")
    return False


# ============ MAIN ============
def main():
    user = os.environ.get("KNOX_USER", "").strip()
    password = os.environ.get("KNOX_PASS", "").strip()

    if not user or not password:
        raise RuntimeError("Missing KNOX_USER or KNOX_PASS environment secrets.")

    now_pkt = datetime.now(PKT)
    hr, minute = now_pkt.hour, now_pkt.minute
    log("=" * 60)
    log(f"KNOX AUTO SCHEDULER | {now_pkt.strftime('%Y-%m-%d %H:%M:%S')} PKT")
    log("=" * 60)

    # ============ AUTH & DEVICE ============
    try:
        token, secret = login(user, password)
    except Exception as e:
        log_err(f"Login failed: {e}")
        sys.exit(1)

    try:
        dev = get_device(token, secret)
    except Exception as e:
        log_err(f"Device discovery failed: {e}")
        sys.exit(1)

    # ============ READ LIVE STATUS ============
    log("📊 Reading live status...")
    soc, current_mode = get_live_status(token, secret, dev)

    soc_str = f"{soc:.1f}%" if soc is not None else "unreadable"
    mode_str = current_mode if current_mode else "unknown"
    log(f"   Device SN: {dev['sn']} | SOC: {soc_str} | Mode: {mode_str}")

    # ============ NIGHT WINDOW: 11:30 PM – 07:29 AM PKT → Force SUB ============
    is_night_wapda = (
        (hr == 23 and minute >= 30)
        or (0 <= hr <= 6)
        or (hr == 7 and minute < 30)
    )

    if is_night_wapda:
        if current_mode == "SUB":
            log("✓ NIGHT WINDOW (11:30 PM – 07:29 AM PKT) → already in SUB")
        elif current_mode is None:
            log("⚠️ NIGHT WINDOW → mode unreadable, HOLDING (no command sent)")
        else:
            log("🕐 NIGHT WINDOW (11:30 PM – 07:29 AM PKT) → Enforcing SUB (WAPDA)")
            ok = set_inverter_mode(token, secret, dev, KEY_SUB, "SUB")
            if not ok:
                log_err("Night window command failed.")
        return

    # ============ MORNING WINDOW: 07:30 AM – 01:59 PM PKT → SOC-based ============
    is_morning = (
        (hr == 7 and minute >= 30)
        or (8 <= hr <= 13)
    )

    if is_morning:
        if soc is None:
            log("⚠️ MORNING WINDOW → SOC unreadable, HOLDING (no command sent)")
        elif current_mode is None:
            log("⚠️ MORNING WINDOW → mode unreadable, HOLDING (no command sent)")
        elif soc < SOC_THRESHOLD:
            if current_mode == "SUB":
                log(f"✓ Morning → already SUB (SOC {soc:.1f}% < {SOC_THRESHOLD}%)")
            else:
                log(f"→ Morning → switching to SUB (SOC {soc:.1f}% < {SOC_THRESHOLD}%)")
                ok = set_inverter_mode(token, secret, dev, KEY_SUB, "SUB")
                if not ok:
                    log_err("SUB switch failed.")
        else:
            if current_mode == "SBU":
                log(f"✓ Morning → already SBU (SOC {soc:.1f}% ≥ {SOC_THRESHOLD}%)")
            else:
                log(f"→ Morning → switching to SBU (SOC {soc:.1f}% ≥ {SOC_THRESHOLD}%)")
                ok = set_inverter_mode(token, secret, dev, KEY_SBU, "SBU")
                if not ok:
                    log_err("SBU switch failed.")
        return

    # ============ AFTERNOON/EVENING: HOLD ============
    log("🕒 AFTERNOON/EVENING HOLD — keeping current mode")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        log_err(f"Fatal: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
