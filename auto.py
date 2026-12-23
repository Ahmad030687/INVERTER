import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

DESS_BASE = "https://web.dessmonitor.com/public/"
STATE_FILE = Path("autopilot_state.json")
STATUS_FILE = Path("status.json")
PKT = timezone(timedelta(hours=5))

BATTERY_THRESHOLD = 42.0
NIGHT_START_HHMM = 2300  # 11:00 PM PKT
MORNING_END_HHMM = 700   # 07:00 AM PKT


def sha1_hex(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def http_get_json(url: str, timeout: int = 15) -> dict:
    req = Request(url, headers={"User-Agent": "KnoxAutopilot/1.0"})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def dess_call(query: str, user: str, pass_sha1: str, company_key: str,
              token: str | None = None, secret: str | None = None) -> dict:
    salt = str(int(time.time() * 1000))
    if token and secret:
        sign = sha1_hex(f"{salt}{secret}{token}{query}")
        url = f"{DESS_BASE}?sign={sign}&salt={salt}&token={token}{query}"
    else:
        sign = sha1_hex(f"{salt}{pass_sha1}{query}")
        url = f"{DESS_BASE}?sign={sign}&salt={salt}{query}"

    if "company-key=" not in url and company_key and not token:
        url += f"&company-key={company_key}"
    return http_get_json(url)


def auth_dess(user: str, password: str, company_keys: list[str]) -> tuple[str, str]:
    pass_sha1 = sha1_hex(password)
    last_err = "auth failed"
    for ck in company_keys:
        q = f"&action=authSource&usr={quote(user, safe='')}&source=1"
        if ck:
            q += f"&company-key={ck}"
        res = dess_call(q, user, pass_sha1, ck)
        if res.get("err") == 0 and isinstance(res.get("dat"), dict):
            token = res["dat"].get("token")
            secret = res["dat"].get("secret")
            if token and secret:
                return token, secret
        last_err = res.get("desc") or str(res)
    raise RuntimeError(f"DESS auth error: {last_err}")


def discover_device(user: str, pass_sha1: str, ck: str, token: str, secret: str) -> dict:
    plants = dess_call("&action=webQueryPlants&source=1", user, pass_sha1, ck, token, secret)
    if plants.get("err") != 0:
        raise RuntimeError(f"webQueryPlants failed: {plants}")
    plant_list = (plants.get("dat") or {}).get("plant") or []
    if not plant_list:
        raise RuntimeError("No plant found")
    pid = plant_list[0]["pid"]

    devs = dess_call(f"&action=webQueryDeviceEs&source=1&pid={pid}", user, pass_sha1, ck, token, secret)
    if devs.get("err") != 0:
        raise RuntimeError(f"webQueryDeviceEs failed: {devs}")
    dev_list = (devs.get("dat") or {}).get("device") or []
    inv = next((d for d in dev_list if d.get("devcode")), None)
    if not inv:
        raise RuntimeError("No inverter found")
    return {
        "pn": inv.get("pn", ""),
        "sn": inv.get("sn", ""),
        "devcode": inv.get("devcode", ""),
        "devaddr": inv.get("devaddr", ""),
    }


def flatten_items(dat, out: list[dict]) -> None:
    if not isinstance(dat, dict):
        return
    pars = dat.get("pars")
    if isinstance(pars, dict):
        for arr in pars.values():
            if isinstance(arr, list):
                for p in arr:
                    if isinstance(p, dict):
                        out.append({
                            "id": str(p.get("id", "")).lower(),
                            "name": str(p.get("par") or p.get("id") or "").strip(),
                            "val": str(p.get("val", "")).strip(),
                            "unit": str(p.get("unit", "")).strip(),
                        })


def parse_float(text: str) -> float | None:
    cleaned = "".join(ch for ch in text if ch in "0123456789.-")
    if not cleaned or cleaned in ("-", ".", "-."):
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_watts(val: str, unit: str) -> int | None:
    num = parse_float(val)
    if num is None:
        return None
    combo = f"{val} {unit}".lower()
    if "kw" in combo:
        return int(round(num * 1000))
    return int(round(num))


def extract_telemetry(items: list[dict]) -> dict:
    pv_w = 0
    pv_v = 0.0
    pv_a = 0.0
    load_w = 0
    load_v = 230.0
    grid_w = 0
    grid_v = 0.0
    grid_a = 0.0
    batt_soc = 0.0
    batt_v = 0.0
    batt_a = 0.0
    mode = None

    for p in items:
        t = f"{p['name']} {p['id']}".lower()
        u = p["unit"].lower()
        num = parse_float(p["val"])
        w = parse_watts(p["val"], p["unit"])

        if "output source priority" in t or "bse_output_source_priority" in t:
            v = p["val"].upper()
            if "SUB" in v or v == "0":
                mode = "SUB"
            elif "SBU" in v or v == "1":
                mode = "SBU"

        block_ah = (
            p["id"].startswith("bse_")
            or "ah" in t
            or "ah" in u
            or "cutoff" in t
            or "rated" in t
            or "design" in t
        )
        if not block_ah and num is not None and 0 < num <= 100 and (
            "soc" in t or "battery_capacity" in t or "battery percentage" in t
        ):
            batt_soc = num
        elif num is not None and num > 0 and "battery_voltage" in t:
            batt_v = num
        elif num is not None and "battery" in t and ("current" in t or "curr" in t):
            batt_a = num
        elif w is not None and w > 0 and (
            "pv_total_power" in t or "pv_output_power" in t or "pv1_power" in t
            or "solar_power" in t or ("pv" in t and ("power" in t or "watt" in t))
        ):
            pv_w = max(pv_w, w)
        elif num is not None and num > 0 and ("pv" in t or "solar" in t) and "voltage" in t:
            pv_v = max(pv_v, num)
        elif num is not None and num >= 0 and ("pv" in t or "solar" in t) and ("current" in t or "curr" in t):
            pv_a = max(pv_a, num)
        elif w is not None and w > 0 and (
            "active_load_power" in t or "output_active_power" in t or "ac_output_active_power" in t
            or "load_active_power" in t or "load_power" in t or ("load" in t and ("power" in t or "watt" in t))
        ):
            load_w = max(load_w, w)
        elif num is not None and num > 50 and "output" in t and "voltage" in t and "pv" not in t:
            load_v = num
        elif num is not None and num > 0 and ("grid_voltage" in t or "ac input voltage" in t):
            grid_v = num
        elif num is not None and num >= 0 and ("grid_current" in t or "ac input current" in t):
            grid_a = max(grid_a, num)
        elif w is not None and ("grid_in_power" in t or "grid power" in t):
            grid_w = max(grid_w, w)

    if pv_a == 0.0 and pv_w > 0 and pv_v > 10:
        pv_a = round(pv_w / pv_v, 2)

    return {
        "mode": mode or "SBU",
        "pvW": pv_w,
        "pvV": round(pv_v, 1),
        "pvA": round(pv_a, 2),
        "loadW": load_w,
        "loadV": round(load_v, 1),
        "gridW": 0 if grid_v < 110 else grid_w,
        "gridV": round(grid_v, 1),
        "gridA": 0.0 if grid_v < 110 else round(grid_a, 2),
        "battSoc": round(batt_soc, 1),
        "battV": round(batt_v, 1),
        "battA": round(batt_a, 1),
    }


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"active_mode": None, "last_cmd_ts": 0, "last_cmd_mode": None}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def switch_mode(state: dict, dev: dict, user: str, pass_sha1: str, ck: str,
                token: str, secret: str, target: str, reason: str) -> bool:
    now_ts = int(time.time())
    if state.get("active_mode") == target:
        print(f"[SKIP] Already in {target} ({reason})")
        return False
    if state.get("last_cmd_mode") == target and (now_ts - int(state.get("last_cmd_ts", 0))) < 180:
        print(f"[GUARD] Duplicate {target} suppressed within 180s")
        return False

    val = "0" if target == "SUB" else "1"
    q = (
        f"&action=ctrlDevice&source=1&pn={dev['pn']}&devcode={dev['devcode']}"
        f"&devaddr={dev['devaddr']}&sn={dev['sn']}&id=bse_output_source_priority&val={val}&i18n=en_US"
    )
    res = dess_call(q, user, pass_sha1, ck, token, secret)
    if res.get("err") == 0:
        state["active_mode"] = target
        state["last_cmd_mode"] = target
        state["last_cmd_ts"] = now_ts
        print(f"[CMD OK] Switched to {target} ({reason})")
        return True

    print(f"[CMD ERR] {res}")
    return False


def main() -> None:
    user = os.environ.get("DESS_USER", "").strip()
    password = os.environ.get("DESS_PASS", "").strip()
    ck_env = os.environ.get("DESS_COMPANY_KEY", "").strip()
    if not user or not password:
        raise RuntimeError("Missing DESS_USER or DESS_PASS secret")

    company_keys = [k for k in [ck_env, "bnrl_frRFjEz8Mkn", ""] if k is not None]
    pass_sha1 = sha1_hex(password)
    state = load_state()

    token, secret = auth_dess(user, password, company_keys)
    dev = discover_device(user, pass_sha1, company_keys[0], token, secret)

    qs = (
        f"source=1&devcode={dev['devcode']}&pn={dev['pn']}"
        f"&devaddr={dev['devaddr']}&sn={dev['sn']}&i18n=en_US"
    )
    items: list[dict] = []
    for action in ("querySPDeviceLastData", "queryDeviceParsEs", "webQueryDeviceEnergyFlowEs"):
        try:
            res = dess_call(f"&action={action}&{qs}", user, pass_sha1, company_keys[0], token, secret)
            if res.get("err") == 0:
                flatten_items(res.get("dat"), items)
        except Exception as exc:
            print(f"[WARN] {action}: {exc}")

    tele = extract_telemetry(items)
    soc = tele["battSoc"]
    if state.get("active_mode") is None:
        state["active_mode"] = tele["mode"]

    now_pkt = datetime.now(PKT)
    hhmm = now_pkt.hour * 100 + now_pkt.minute

    if hhmm >= NIGHT_START_HHMM or hhmm < MORNING_END_HHMM:
        switch_mode(
            state, dev, user, pass_sha1, company_keys[0], token, secret,
            "SUB", f"Night rule {now_pkt.strftime('%H:%M')} PKT"
        )
    else:
        if soc >= BATTERY_THRESHOLD:
            switch_mode(
                state, dev, user, pass_sha1, company_keys[0], token, secret,
                "SBU", f"Day rule {now_pkt.strftime('%H:%M')} PKT, SOC {soc}% >= {BATTERY_THRESHOLD}%"
            )
        else:
            print(f"[HOLD] SOC {soc}% < {BATTERY_THRESHOLD}% — keeping {state['active_mode']}")

    save_state(state)

    status_payload = {
        "updated_pkt": now_pkt.strftime("%Y-%m-%d %H:%M:%S PKT"),
        "sn": dev["sn"],
        "active_mode": state["active_mode"],
        "rule": "23:00-07:00 SUB | >=07:00 & SOC>=42% SBU",
        "telemetry": tele,
    }
    STATUS_FILE.write_text(json.dumps(status_payload, indent=2), encoding="utf-8")
    print(json.dumps(status_payload, indent=2))


if __name__ == "__main__":
    main()
