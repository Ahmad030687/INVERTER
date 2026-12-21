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


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def dess_get(query: str, token: str = None, secret: str = None, password: str = None) -> dict:
    salt = str(int(time.time() * 1000))
    if token and secret:
        raw = f"{salt}{secret}{token}{query}"
        url = f"{DESS_BASE}?sign={sha1(raw)}&salt={salt}&token={token}{query}"
    else:
        p_hash = sha1(password)
        raw = f"{salt}{p_hash}{query}"
        url = f"{DESS_BASE}?sign={sha1(raw)}&salt={salt}{query}"

    req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def login(user: str, password: str):
    for ck in COMPANY_KEYS:
        q = f"&action=authSource&usr={quote(user)}&source=1&company-key={ck}"
        res = dess_get(q, password=password)
        if res.get("err") == 0 and res.get("dat"):
            return res["dat"]["token"], res["dat"]["secret"]
    raise RuntimeError("Knox Hybrid login failed. Check KNOX_USER and KNOX_PASS secrets.")


def get_device(token: str, secret: str) -> dict:
    plants = dess_get("&action=webQueryPlants&source=1", token=token, secret=secret)
    if plants.get("err") != 0:
        raise RuntimeError(f"Failed to fetch plants: {plants}")
    pid = plants["dat"]["plant"][0]["pid"]

    devs = dess_get(f"&action=webQueryDeviceEs&source=1&pid={pid}", token=token, secret=secret)
    for d in devs.get("dat", {}).get("device", []):
        if d.get("devcode"):
            return {
                "pn": d["pn"],
                "sn": d["sn"],
                "devcode": d["devcode"],
                "devaddr": d["devaddr"],
            }
    raise RuntimeError("No active inverter found on account.")


def get_battery_soc_and_mode(token: str, secret: str, dev: dict):
    qs = (
        f"source=1&devcode={dev['devcode']}&pn={dev['pn']}"
        f"&devaddr={dev['devaddr']}&sn={dev['sn']}&i18n=en_US"
    )
    soc = None
    current_mode = None

    for action in ("querySPDeviceLastData", "queryDeviceParsEs"):
        res = dess_get(f"&action={action}&{qs}", token=token, secret=secret)
        pars = res.get("dat", {}).get("pars", {})
        if not isinstance(pars, dict):
            continue
        for section in pars.values():
            if not isinstance(section, list):
                continue
            for p in section:
                label = f"{p.get('par', '')} {p.get('id', '')}".lower()
                val_str = str(p.get("val", "")).strip()
                if ("soc" in label or "battery capacity" in label or "battery percentage" in label) and val_str:
                    try:
                        num = float(val_str.replace("%", "").strip())
                        if num > 0:
                            soc = num
                    except ValueError:
                        pass
                if "output source priority" in label or "bse_output_source_priority" in label:
                    current_mode = val_str.upper()

    return soc, current_mode


def set_inverter_mode(token: str, secret: str, dev: dict, target_mode: str):
    # SUB = 0, SBU = 1
    val = "0" if target_mode == "SUB" else "1"
    q = (
        f"&action=ctrlDevice&source=1&pn={dev['pn']}&devcode={dev['devcode']}"
        f"&devaddr={dev['devaddr']}&sn={dev['sn']}"
        f"&id=bse_output_source_priority&val={val}&i18n=en_US"
    )
    res = dess_get(q, token=token, secret=secret)
    if res.get("err") == 0:
        print(f"[SUCCESS] Inverter switched to {target_mode} (val={val})")
    else:
        print(f"[WARN] Cloud response for {target_mode}: {res}")


def main():
    user = os.environ.get("KNOX_USER", "").strip()
    password = os.environ.get("KNOX_PASS", "").strip()
    if not user or not password:
        raise RuntimeError("Missing KNOX_USER or KNOX_PASS environment secrets.")

    now_pkt = datetime.now(PKT)
    print(f"=== KNOX AUTO SCHEDULER | PKT Time: {now_pkt.strftime('%Y-%m-%d %H:%M:%S')} ===")

    token, secret = login(user, password)
    dev = get_device(token, secret)
    soc, current_mode = get_battery_soc_and_mode(token, secret, dev)
    print(f"Device SN: {dev['sn']} | Battery SOC: {soc}% | Reported Mode: {current_mode}")

    # Window 1: 02:00 AM to 02:29 AM PKT -> Switch to SUB if battery < 42%
    if now_pkt.hour == 2 and now_pkt.minute < 30:
        if soc is not None and soc >= 42.0:
            print(f"Battery is already {soc}% (>= 42%). Ensuring SBU mode.")
            if current_mode != "SBU":
                set_inverter_mode(token, secret, dev, "SBU")
        else:
            print("02:00 AM window active and battery < 42%. Switching to SUB mode...")
            set_inverter_mode(token, secret, dev, "SUB")

    # Window 2: 02:30 AM to 11:59 AM PKT -> Restore SBU as soon as battery reaches >= 42%
    elif (now_pkt.hour == 2 and now_pkt.minute >= 30) or (3 <= now_pkt.hour <= 11):
        if soc is not None and soc >= 42.0:
            if current_mode == "SBU":
                print(f"Battery is {soc}% (>= 42%) and already in SBU mode. No action needed.")
            else:
                print(f"Battery reached {soc}% (>= 42%)! Restoring SBU mode...")
                set_inverter_mode(token, secret, dev, "SBU")
        else:
            print(f"Battery is {soc}% (< 42%). Keeping SUB mode until 42%.")
    else:
        print("Outside night schedule window (02:00 - 12:00 PKT). Status check complete.")


if __name__ == "__main__":
    main()

