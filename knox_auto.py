"""
KNOX AUTO SCHEDULER — Cloud night auto-charge (phone-off safe)
- Night   (11:30 PM – 07:29 AM PKT): capture baseline, charge 2A, stop at baseline + 5%, hold
- Morning (07:30 AM – 01:59 PM PKT): SOC < 42% → SUB, else SBU
- Afternoon/Evening: hold
- State persisted in night_state.json (committed back to repo)
"""
import hashlib, json, os, sys, time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

DESS_BASE = "https://web.dessmonitor.com/public/"
COMPANY_KEYS = ["bnrl_frRFjEz8Mkn", ""]
PKT = timezone(timedelta(hours=5))

KEY_SUB = "0"
KEY_SBU = "1"
SOC_THRESHOLD = 42.0

NIGHT_MAX_ADD = 5.0       # ← ONLY 5% over baseline
NIGHT_CHARGE_A = 2        # ← 2A charge

READ_RETRIES = 3
READ_TIMEOUT = 20
CMD_TIMEOUT = 30

STATE_FILE = Path("night_state.json")
CHARGE_COOLDOWN_S = 600   # 10 min between charge/stop commands
MODE_COOLDOWN_S = 300     # 5 min between mode commands
MAX_CHARGE_ATTEMPTS = 9   # ~90 min of retries before giving up
MAX_STOP_ATTEMPTS = 9


def log(m):
    print(f"[{datetime.now(PKT).strftime('%H:%M:%S')}] {m}", flush=True)

def log_err(m):
    print(f"[{datetime.now(PKT).strftime('%H:%M:%S')}] [ERR] {m}", file=sys.stderr, flush=True)

def sha1(t): return hashlib.sha1(t.encode("utf-8")).hexdigest()


def dess_get(query, token=None, secret=None, password=None, retries=READ_RETRIES, timeout=READ_TIMEOUT):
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
                raise ValueError("No auth")
            req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                if not body: raise ValueError("Empty body")
                data = json.loads(body)
                if not isinstance(data, dict): raise ValueError("Non-dict")
                return data
        except Exception as e:
            last_err = e
            log(f"  retry {attempt}/{retries}: {e}")
            if attempt < retries:
                time.sleep(2 ** attempt)
    raise last_err or RuntimeError("dess_get failed")


def login(user, password):
    for ck in COMPANY_KEYS:
        try:
            q = f"&action=authSource&usr={quote(user)}&source=1&company-key={ck}"
            res = dess_get(q, password=password, retries=2)
            if isinstance(res, dict) and res.get("err") == 0:
                dat = res.get("dat") or {}
                if dat.get("token") and dat.get("secret"):
                    return dat["token"], dat["secret"]
        except Exception as e:
            log(f"  login err: {e}")
    raise RuntimeError("Login failed")


def get_device(token, secret):
    plants = dess_get("&action=webQueryPlants&source=1", token=token, secret=secret, retries=2)
    if not isinstance(plants, dict) or plants.get("err") != 0:
        raise RuntimeError(f"plants failed: {plants}")
    plant_list = (plants.get("dat") or {}).get("plant") or []
    if not plant_list: raise RuntimeError("No plant")
    pid = plant_list[0].get("pid")
    devs = dess_get(f"&action=webQueryDeviceEs&source=1&pid={pid}", token=token, secret=secret, retries=2)
    if not isinstance(devs, dict) or devs.get("err") != 0:
        raise RuntimeError(f"devs failed: {devs}")
    for d in (devs.get("dat") or {}).get("device") or []:
        if isinstance(d, dict) and d.get("devcode"):
            return {"pn": d.get("pn", ""), "sn": d.get("sn", ""),
                    "devcode": d["devcode"], "devaddr": d.get("devaddr", "")}
    raise RuntimeError("No inverter")


def collect_params(obj, out, seen):
    if not obj or not isinstance(obj, (dict, list)) or id(obj) in seen: return
    seen.add(id(obj))
    if isinstance(obj, list):
        for i in obj: collect_params(i, out, seen)
        return
    val = obj.get("val") if "val" in obj else obj.get("value")
    name = obj.get("par") or obj.get("name") or obj.get("key") or obj.get("id") or ""
    pid = obj.get("id") or obj.get("key") or name
    unit = obj.get("unit") or ""
    if val is not None and str(val) != "" and (name or pid):
        out.append({"id": str(pid).lower(), "name": str(name).lower(),
                    "val": str(val).strip(), "unit": str(unit).strip().lower()})
    for k, v in obj.items():
        if k in ("val", "value", "unit", "par", "name", "id", "key"): continue
        if isinstance(v, (dict, list)): collect_params(v, out, seen)
        elif v is not None and str(v) != "":
            out.append({"id": str(k).lower(), "name": str(k).lower(), "val": str(v), "unit": ""})


def parse_items(items):
    soc = None; mode = None
    chg_a = 0.0; dis_a = 0.0
    ids = {"current": None, "source": None}

    def to_f(s):
        try: return float(str(s).replace("%", "").replace("A", "").replace("W", "").replace("V", "").strip())
        except: return None

    for p in items:
        label = f"{p['name']} {p['id']}"
        val = p["val"]; unit = p["unit"]; num = to_f(val)

        if "output source priority" in label or "bse_output_source_priority" in p["id"]:
            v = val.upper()
            if "SUB" in v or "UTILITY-BATTERY" in v or v == "0": mode = "SUB"
            elif "SBU" in v or "BATTERY-UTILITY" in v or v == "1": mode = "SBU"

        if any(k in label for k in ("charger current", "charge current", "max_charge_current",
                                     "max_charger_current", "ac_charger_current")):
            if any(k in label for k in ("ac", "grid", "mains", "utility")):
                if not ids["current"]: ids["current"] = p["id"]
        if "charger source" in label or "charge source" in label or "charger_priority" in label:
            if not ids["source"]: ids["source"] = p["id"]

        is_ah = "ah" in unit or "ah" in val.lower()
        is_cfg = any(b in label for b in ("cutoff", "rated", "design", "max_charge", "max_charger"))
        if not is_ah and not is_cfg and num is not None and 0 < num <= 100:
            if "soc" in label or "battery percentage" in label or "battery percent" in label:
                soc = num

        if "charg" in label and "discharg" not in label and "current" in label and num is not None:
            chg_a = max(chg_a, abs(num))
        if "discharg" in label and "current" in label and num is not None:
            dis_a = max(dis_a, abs(num))

    return {"soc": soc, "mode": mode, "chg_a": chg_a, "dis_a": dis_a, "ids": ids}


def get_status(token, secret, dev):
    qs = (f"source=1&devcode={quote(str(dev['devcode']))}"
          f"&pn={quote(str(dev['pn']))}"
          f"&devaddr={quote(str(dev['devaddr']))}"
          f"&sn={quote(str(dev['sn']))}&i18n=en_US")
    items = []
    try:
        r = dess_get(f"&action=querySPDeviceLastData&{qs}", token=token, secret=secret, retries=2)
        if isinstance(r, dict) and r.get("err") == 0 and r.get("dat"):
            collect_params(r["dat"], items, set())
    except Exception as e:
        log(f"  lastdata err: {e}")
    try:
        r2 = dess_get(f"&action=queryDeviceParsEs&{qs}", token=token, secret=secret, retries=1, timeout=15)
        if isinstance(r2, dict) and r2.get("err") == 0 and r2.get("dat"):
            collect_params(r2["dat"], items, set())
    except Exception as e:
        log(f"  pars err: {e}")
    return parse_items(items)


def set_mode(token, secret, dev, mode):
    val = KEY_SUB if mode == "SUB" else KEY_SBU
    q = (f"&action=ctrlDevice&source=1&pn={quote(str(dev['pn']))}"
         f"&devcode={quote(str(dev['devcode']))}&devaddr={quote(str(dev['devaddr']))}"
         f"&sn={quote(str(dev['sn']))}&id=bse_output_source_priority&val={val}&i18n=en_US")
    try:
        res = dess_get(q, token=token, secret=secret, retries=1, timeout=CMD_TIMEOUT)
        if isinstance(res, dict) and res.get("err") == 0:
            log(f"  mode→{mode} OK"); return True
        log_err(f"  mode→{mode} fail: {res}"); return False
    except Exception as e:
        log_err(f"  mode→{mode} err: {e}"); return False


def ctrl_param(token, secret, dev, pid, val):
    q = (f"&action=ctrlDevice&source=1&pn={quote(str(dev['pn']))}"
         f"&devcode={quote(str(dev['devcode']))}&devaddr={quote(str(dev['devaddr']))}"
         f"&sn={quote(str(dev['sn']))}&id={quote(pid)}&val={quote(str(val))}&i18n=en_US")
    try:
        res = dess_get(q, token=token, secret=secret, retries=1, timeout=CMD_TIMEOUT)
        return isinstance(res, dict) and res.get("err") == 0
    except Exception as e:
        log_err(f"  ctrl {pid}={val} err: {e}"); return False


def send_charge(token, secret, dev, ids, amps):
    tried = []
    if ids.get("current"): tried.append(ids["current"])
    for fb in ("bse_max_ac_charger_current", "bse_ac_charger_current",
               "bse_max_charger_current", "bse_charger_current",
               "bse_grid_charge_current", "bse_battery_max_charging_current"):
        if fb not in tried: tried.append(fb)
    for pid in tried:
        if ctrl_param(token, secret, dev, pid, amps):
            log(f"  charge={amps}A via {pid} OK"); return True
    log_err(f"  charge={amps}A ALL IDs failed"); return False


def enable_charger_source(token, secret, dev, ids):
    tried = []
    if ids.get("source"): tried.append(ids["source"])
    for fb in ("bse_charger_source_priority", "bse_charge_source_priority"):
        if fb not in tried: tried.append(fb)
    for pid in tried:
        if ctrl_param(token, secret, dev, pid, "1"):
            log(f"  charger source=1 via {pid} OK"); return True
    return False


def load_state():
    try:
        if STATE_FILE.exists(): return json.loads(STATE_FILE.read_text())
    except Exception as e:
        log(f"  state load err: {e}")
    return {"key": None, "baseline": None}

def save_state(st):
    try: STATE_FILE.write_text(json.dumps(st, indent=2))
    except Exception as e: log(f"  state save err: {e}")


def night_key(now_pkt):
    d = now_pkt.date()
    if now_pkt.hour < 12:
        d = d.fromordinal(d.toordinal() - 1)
    return d.isoformat()

def is_night(p):
    h, m = p.hour, p.minute
    return (h == 23 and m >= 30) or (0 <= h <= 6) or (h == 7 and m < 30)

def is_morning(p):
    h, m = p.hour, p.minute
    return (h == 7 and m >= 30) or (8 <= h <= 13)


def main():
    user = os.environ.get("KNOX_USER", "").strip()
    password = os.environ.get("KNOX_PASS", "").strip()
    if not user or not password: raise RuntimeError("Missing KNOX_USER/KNOX_PASS")

    now = datetime.now(PKT)
    log("=" * 60)
    log(f"KNOX AUTO | {now.strftime('%Y-%m-%d %H:%M:%S')} | night={is_night(now)} morning={is_morning(now)}")

    token, secret = login(user, password)
    dev = get_device(token, secret)
    st = get_status(token, secret, dev)
    log(f"SN={dev['sn']} SOC={st['soc']} mode={st['mode']} chgA={st['chg_a']} disA={st['dis_a']}")

    if is_night(now):
        state = load_state()
        key = night_key(now)

        if state.get("key") != key or state.get("baseline") is None:
            baseline = st["soc"]
            if baseline is None or baseline <= 0:
                log("  baseline unavailable — holding"); return
            state = {"key": key, "baseline": baseline, "baseline_set_at": now.isoformat(),
                     "last_mode_at": 0, "last_charge_at": 0, "last_stop_at": 0,
                     "charge_attempts": 0, "stop_attempts": 0}
            log(f"  NEW NIGHT — baseline captured: {baseline}%")
            save_state(state)

        baseline = state["baseline"]
        target = baseline + NIGHT_MAX_ADD
        log(f"  baseline={baseline}% target≤{target}%")

        # 1) ensure SUB mode
        if st["mode"] != "SUB":
            if time.time() - state.get("last_mode_at", 0) >= MODE_COOLDOWN_S:
                if set_mode(token, secret, dev, "SUB"):
                    state["last_mode_at"] = int(time.time())
            else:
                log("  mode cooldown active")
        else:
            log("  already SUB")

        # 2) charge / stop
        if st["soc"] is None:
            log("  SOC unknown — hold")
        elif st["soc"] >= target - 0.1:
            if st["chg_a"] > 0.5:
                if time.time() - state.get("last_stop_at", 0) >= CHARGE_COOLDOWN_S and state.get("stop_attempts", 0) < MAX_STOP_ATTEMPTS:
                    log(f"  at limit ({st['soc']}%) — STOP")
                    if send_charge(token, secret, dev, st["ids"], 0):
                        state["last_stop_at"] = int(time.time())
                        state["stop_attempts"] = state.get("stop_attempts", 0) + 1
                else:
                    log("  stop cooldown or attempts exhausted")
            else:
                log(f"  at limit ({st['soc']}%) — already stopped, hold")
        elif st["soc"] < target - 0.5 and st["chg_a"] < 0.3:
            if time.time() - state.get("last_charge_at", 0) >= CHARGE_COOLDOWN_S and state.get("charge_attempts", 0) < MAX_CHARGE_ATTEMPTS:
                log(f"  below limit + idle → charge {NIGHT_CHARGE_A}A")
                enable_charger_source(token, secret, dev, st["ids"])
                time.sleep(2)
                if send_charge(token, secret, dev, st["ids"], NIGHT_CHARGE_A):
                    state["last_charge_at"] = int(time.time())
                    state["charge_attempts"] = state.get("charge_attempts", 0) + 1
            else:
                log("  charge cooldown or attempts exhausted")
        else:
            log(f"  charging live ({st['chg_a']}A) — monitor")
            state["charge_attempts"] = 0

        save_state(state)
        return

    if is_morning(now):
        if st["soc"] is None:
            log("  SOC unknown — hold"); return
        target_mode = "SUB" if st["soc"] < SOC_THRESHOLD else "SBU"
        if st["mode"] == target_mode:
            log(f"  already {target_mode}")
        else:
            log(f"  morning → {target_mode} (SOC {st['soc']}%)")
            set_mode(token, secret, dev, target_mode)
        return

    log("  afternoon/evening — hold")


if __name__ == "__main__":
    try: main()
    except SystemExit: raise
    except Exception as e:
        log_err(f"FATAL: {type(e).__name__}: {e}")
        import traceback; traceback.print_exc()
        sys.exit(1)
