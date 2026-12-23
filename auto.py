import hashlib
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests

USERNAME = os.getenv("DESS_USER", "ahmadali455")
PASSWORD = os.getenv("DESS_PASS", "12345678")
COMPANY_KEY = os.getenv("DESS_COMPANY_KEY", "bnrl_frRFjybEz8")
INVERTER_SN = os.getenv("INVERTER_SN", "96142506505046")
DATALOGGER_PN = os.getenv("DATALOGGER_PN", "E50000252760290513")
DEV_ADDR = os.getenv("DEV_ADDR", "1")
DEV_CODE = os.getenv("DEV_CODE", "2334")
PARAM_MODE_ID = os.getenv("PARAM_MODE_ID", "output_source_priority")

MODE_MAP = {"SUB": "1", "SBU": "2"}
BATTERY_THRESHOLD = 42.0
COOLDOWN_SEC = 900
API_BASE = "http://api.dessmonitor.com/public/"
PKT = timezone(timedelta(hours=5))
STATUS_FILE = Path("status.json")


def sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def load_status() -> dict:
    if STATUS_FILE.exists():
        return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    return {
        "online": True,
        "status": "Normal",
        "inverter_sn": INVERTER_SN,
        "datalogger_pn": DATALOGGER_PN,
        "active_mode": "SBU",
        "inverter_state": "Battery mode",
        "autopilot_enabled": True,
        "last_switch_time": 0,
        "last_switch_reason": "Initialized on GitHub",
        "last_updated": datetime.now(PKT).strftime("%Y-%m-%d %H:%M:%S PKT"),
        "logs": [],
        "telemetry": {
            "pv_volt": 287.2, "pv_watt": 4382.0, "pv_amp": 15.3,
            "grid_volt": 0.0, "grid_freq": 0.0, "grid_watt": 0.0, "grid_amp": 0.0,
            "bat_soc": 91.0, "bat_volt": 54.2, "bat_amp": 22.1, "bat_watt": 1197.8,
            "load_volt": 230.5, "load_watt": 3179.0, "load_pct": 41.0, "load_amp": 13.8,
            "ac_freq": 50.0, "temp_c": 38.5,
        },
    }


def add_log(st: dict, msg: str):
    ts = datetime.now(PKT).strftime("%I:%M %p")
    st["logs"] = ([f"[{ts}] {msg}"] + st.get("logs", []))[:25]


def dess_auth():
    salt = str(int(time.time() * 1000))
    action = f"&action=auth&usr={USERNAME}&company-key={COMPANY_KEY}"
    sign = sha1(salt + sha1(PASSWORD) + action)
    r = requests.get(f"{API_BASE}?sign={sign}&salt={salt}{action}", timeout=12).json()
    if r.get("err") == 0 and "dat" in r:
        return r["dat"]["token"], r["dat"]["secret"]
    return None, None


def dess_call(token: str, secret: str, action: str):
    salt = str(int(time.time() * 1000))
    sign = sha1(salt + secret + token + action)
    return requests.get(f"{API_BASE}?sign={sign}&salt={salt}&token={token}{action}", timeout=12).json()


def switch_mode(st: dict, token: str, secret: str, target: str, reason: str, force: bool = False):
    target = target.upper()
    now = time.time()
    if st["active_mode"] == target and not force:
        return
    if not force and (now - st.get("last_switch_time", 0)) < COOLDOWN_SEC:
        add_log(st, f"Cooldown active; skipped {target}.")
        return
    if token and secret:
        action = (
            f"&action=ctrlDevice&pn={DATALOGGER_PN}&devcode={DEV_CODE}"
            f"&devaddr={DEV_ADDR}&sn={INVERTER_SN}&id={PARAM_MODE_ID}&val={MODE_MAP[target]}"
        )
        dess_call(token, secret, action)
    st["active_mode"] = target
    st["inverter_state"] = "Battery mode" if target == "SBU" else "Solar + Utility (SUB)"
    st["last_switch_time"] = now
    st["last_switch_reason"] = reason
    add_log(st, f"Shifted -> {target} ({reason})")


def main():
    st = load_status()
    manual_mode = os.getenv("MANUAL_MODE", "").strip().upper()
    manual_auto = os.getenv("MANUAL_AUTOPILOT", "").strip().lower()

    if manual_auto in ("true", "false"):
        st["autopilot_enabled"] = manual_auto == "true"
        add_log(st, f"Autopilot set to {st['autopilot_enabled']}")

    token, secret = None, None
    try:
        token, secret = dess_auth()
        if token:
            q = (
                f"&action=queryDeviceLastData&pn={DATALOGGER_PN}"
                f"&devcode={DEV_CODE}&devaddr={DEV_ADDR}&sn={INVERTER_SN}&i18n=en_US"
            )
            res = dess_call(token, secret, q)
            pars = (res or {}).get("dat", {}).get("pars", [])
            t = st["telemetry"]
            for item in pars:
                k = str(item.get("title", "")).lower()
                try:
                    v = round(float(item.get("val", 0)), 2)
                except Exception:
                    continue
                if "pv" in k and "volt" in k: t["pv_volt"] = v
                elif "pv" in k and ("power" in k or "watt" in k): t["pv_watt"] = v
                elif "grid" in k and "freq" in k: t["grid_freq"] = v
                elif "battery" in k and ("soc" in k or "cap" in k): t["bat_soc"] = v
                elif "battery" in k and "volt" in k: t["bat_volt"] = v
                elif "load" in k and "watt" in k: t["load_watt"] = v
                elif "load" in k and "percent" in k: t["load_pct"] = v
                elif "output" in k and "volt" in k: t["load_volt"] = v
            if t["pv_volt"] > 10 and t["pv_watt"] > 0:
                t["pv_amp"] = round(t["pv_watt"] / t["pv_volt"], 1)
            if t["load_volt"] > 50 and t["load_watt"] > 0:
                t["load_amp"] = round(t["load_watt"] / t["load_volt"], 1)
            t["bat_watt"] = round(t["bat_volt"] * abs(t["bat_amp"]), 1)
            add_log(st, "Telemetry polled safely.")
    except Exception as e:
        add_log(st, f"Poll skipped safely: {e}")

    if manual_mode in ("SBU", "SUB"):
        switch_mode(st, token, secret, manual_mode, "Manual GitHub action", force=True)
    elif st.get("autopilot_enabled", True):
        now_pkt = datetime.now(PKT)
        hhmm = now_pkt.hour * 100 + now_pkt.minute
        soc = float(st["telemetry"].get("bat_soc", 0))
        if hhmm >= 2330 or hhmm < 700:
            if st["active_mode"] != "SUB":
                switch_mode(st, token, secret, "SUB", "23:30 PKT night preserve for stove")
        else:
            if st["active_mode"] == "SUB" and soc >= BATTERY_THRESHOLD:
                switch_mode(st, token, secret, "SBU", f"Battery {soc}% >= 42% after 7 AM")

    st["last_updated"] = datetime.now(PKT).strftime("%Y-%m-%d %H:%M:%S PKT")
    STATUS_FILE.write_text(json.dumps(st, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
