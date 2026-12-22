import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from urllib.request import Request, urlopen

DESS_BASE = "https://web.dessmonitor.com/public/"
COMPANY_KEYS = ["bnrl_frRFjEz8Mkn", ""]
PKT = timezone(timedelta(hours=5))

# Verified directly from your inverter's CTRL MAP:
# 0 = Solar-Utility-Battery (SUB) | 1 = Solar-Battery-Utility (SBU)
KEY_SUB = "0"
KEY_SBU = "1"


def log(msg: str):
    print(msg, flush=True)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def dess_get(
    query: str,
    token: str = None,
    secret: str = None,
    password: str = None,
    retries: int = 3,
    timeout: int = 20,
) -> dict:
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            salt = str(int(time.time() * 1000))
            if token and secret:
                raw = f"{salt}{secret}{token}{query}"
                url = f"{DESS_BASE}?sign={sha1(raw)}&salt={salt}&token={token}{query}"
            else:
                p_hash = sha1(password)
                raw = f"{salt}{p_hash}{query}"
                url = f"{DESS_BASE}?sign={sha1(raw)}&salt={salt}{query}"

            req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            log(f"[Retry {attempt}/{retries}] Cloud slow: {e}")
            if attempt < retries:
                time.sleep(2)
    raise last_err


def login(user: str, password: str):
    for ck in COMPANY_KEYS:
        q = f"&action=authSource&usr={quote(user)}&source=1&company-key={ck}"
        res = dess_get(q, password=password, timeout=20)
        if res.get("err") == 0 and res.get("dat"):
            return res["dat"]["token"], res["dat"]["secret"]
    raise RuntimeError("Login failed! Check KNOX_USER and KNOX_PASS in GitHub Secrets.")


def get_device(token: str, secret: str) -> dict:
    plants = dess_get("&action=webQueryPlants&source=1", token=token, secret=secret, timeout=20)
    if plants.get("err") != 0:
        raise RuntimeError(f"Failed to fetch plants: {plants}")
    pid = plants["dat"]["plant"][0]["pid"]

    devs = dess_get(f"&action=webQueryDeviceEs&source=1&pid={pid}", token=token, secret=secret, timeout=20)
    for d in devs.get("dat", {}).get("device", []):
        if d.get("devcode"):
            return {
                "pn": d["pn"],
                "sn": d["sn"],
                "devcode": d["devcode"],
                "devaddr": d["devaddr"],
            }
    raise RuntimeError("No active inverter found.")


def get_live_status(token: str, secret: str, dev: dict):
    qs = (
        f"source=1&devcode={dev['devcode']}&pn={dev['pn']}"
        f"&devaddr={dev['devaddr']}&sn={dev['sn']}&i18n=en_US"
    )
    soc = None
    current_mode = None

    # 1. Fast live telemetry
    try:
        res = dess_get(f"&action=querySPDeviceLastData&{qs}", token=token, secret=secret, retries=2, timeout=20)
        pars = res.get("dat", {}).get("pars", {})
        if isinstance(pars, dict):
            for _, section in pars.items():
                if not isinstance(section, list):
                    continue
                for p in section:
                    pid_str = str(p.get("id", "")).lower()
                    par_str = str(p.get("par", "")).lower()
                    unit_str = str(p.get("unit", "")).strip().lower()
                    val_str = str(p.get("val", "")).strip()

                    if pid_str.startswith("bse_") or "ah" in unit_str or "ah" in val_str.lower():
                        continue
                    if any(bad in f"{par_str} {pid_str}" for bad in ("cutoff", "back", "max", "rated", "design")):
                        continue

                    if ("soc" in par_str or "soc" in pid_str or "battery capacity" in par_str or "battery percentage" in par_str):
                        if "%" in unit_str or "%" in val_str or pid_str.startswith("bt_"):
                            try:
                                num = float(val_str.replace("%", "").strip())
                                if 1.0 <= num <= 100.0 and soc is None:
                                    soc = num
                                    log(f"[Live] SOC ({par_str}): {soc}%")
                            except ValueError:
                                pass
    except Exception as e:
        log(f"[WARN] querySPDeviceLastData timeout: {e}")

    # 2. Check current Output Priority & Battery SOC settings (non-blocking)
    try:
        res2 = dess_get(f"&action=queryDeviceParsEs&{qs}", token=token, secret=secret, retries=1, timeout=15)
        pars2 = res2.get("dat", {}).get("pars", {})
        if isinstance(pars2, dict):
            for _, section in pars2.items():
                if not isinstance(section, list):
                    continue
                for p in section:
                    pid_str = str(p.get("id", "")).lower()
                    par_str = str(p.get("par", "")).lower()
                    val_str = str(p.get("val", "")).strip()
                    unit_str = str(p.get("unit", "")).strip()

                    if "bse_output_source_priority" in pid_str or "output source priority" in par_str:
                        v_up = val_str.upper()
                        if "SBU" in v_up or "BATTERY-UTILITY" in v_up or v_up == "1":
                            current_mode = "SBU"
                        elif "SUB" in v_up or "UTILITY-BATTERY" in v_up or v_up == "0":
                            current_mode = "SUB"
                        log(f"[Setting] Output Priority = {val_str} ({current_mode})")
                    elif pid_str.startswith("bse_") and ("soc" in par_str or "battery" in par_str or "back" in par_str):
                        log(f"[Setting] {p.get('par')} ({pid_str}) = {val_str} {unit_str}")
    except Exception as e:
        log(f"[INFO] Settings check skipped (cloud busy): {e}")

    return soc, current_mode


def set_inverter_mode(token: str, secret: str, dev: dict, val: str, label: str):
    q = (
        f"&action=ctrlDevice&source=1&pn={dev['pn']}&devcode={dev['devcode']}"
        f"&devaddr={dev['devaddr']}&sn={dev['sn']}"
        f"&id=bse_output_source_priority&val={val}&i18n=en_US"
    )
    # 45s timeout so Wi-Fi datalogger in Pakistan has full time to reply
    res = dess_get(q, token=token, secret=secret, retries=2, timeout=45)
    if res.get("err") == 0:
        log(f"[SUCCESS] Inverter switched to {label} (val={val})")
    else:
        log(f"[WARN] Cloud response for {label}: {res}")


def main():
    user = os.environ.get("KNOX_USER", "").strip()
    password = os.environ.get("KNOX_PASS", "").strip()
    if not user or not password:
        raise RuntimeError("Missing KNOX_USER or KNOX_PASS environment secrets.")

    now_pkt = datetime.now(PKT)
    log(f"=== KNOX AUTO SCHEDULER | PKT: {now_pkt.strftime('%Y-%m-%d %H:%M:%S')} ===")

    token, secret = login(user, password)
    dev = get_device(token, secret)

    # 1. Night Shift (02:00 AM - 02:59 AM PKT): Force SUB
    if now_pkt.hour == 2:
        log("02:00 AM window -> Enforcing SUB (WAPDA)...")
        set_inverter_mode(token, secret, dev, KEY_SUB, "SUB")
        return

    soc, current_mode = get_live_status(token, secret, dev)
    log(f"Device SN: {dev['sn']} | Real SOC: {soc}% | Current Mode: {current_mode}")

    # 2. Morning Window (06:30 AM - 12:59 PM PKT): Force SUB if <42%, SBU if >=42%
    if (now_pkt.hour == 6 and now_pkt.minute >= 30) or (7 <= now_pkt.hour <= 12):
        if soc is None:
            log("[WARN] SOC unreadable. Holding safely.")
        elif soc < 42.0:
            if current_mode == "SUB":
                log(f"Battery {soc}% (< 42%) -> Already in SUB (WAPDA).")
            else:
                log(f"Battery {soc}% (< 42%) -> Enforcing SUB (WAPDA)...")
                set_inverter_mode(token, secret, dev, KEY_SUB, "SUB")
        else:
            if current_mode == "SBU":
                log(f"Battery {soc}% (>= 42%) -> Already in SBU (WAPDA should be 0.0A).")
            else:
                log(f"Battery {soc}% (>= 42%) -> Enforcing SBU (Solar + Battery)...")
                set_inverter_mode(token, secret, dev, KEY_SBU, "SBU")
    else:
        log("Hold window. No mode change needed.")


if __name__ == "__main__":
    main()
