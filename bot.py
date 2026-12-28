import hashlib, json, os, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone

BASE = "https://web.dessmonitor.com/public/"
KEY = "bnrl_frRFjEz8Mkn"  # DessMonitor public app key
USER, PWD = os.environ["DESS_USER"].strip(), os.environ["DESS_PASS"].strip()
LIVE = os.environ.get("LIVE") == "yes"
CMD = os.environ.get("CMD") or "run"
LIMIT = 42
RETRY = 5 * 60  # wait before going back to SBU
PKT = timezone(timedelta(hours=5))
sha = lambda s: hashlib.sha1(s.encode()).hexdigest()
auth = None

def api(action, **p):
    q = "&" + urllib.parse.urlencode({"action": action, **p, **({} if action == "authSource" else {"source": 1})}, quote_via=urllib.parse.quote, safe="@")
    tries = 1 if action == "ctrlDevice" else 3  # never repeat a write
    for n in range(tries):
        salt = str(int(time.time() * 1000))
        if auth:
            head = {"sign": sha(salt + auth["secret"] + auth["token"] + q), "salt": salt, "token": auth["token"]}
        else:
            head = {"sign": sha(salt + sha(PWD) + q), "salt": salt}
        try:
            with urllib.request.urlopen(BASE + "?" + urllib.parse.urlencode(head) + q, timeout=180 if action == "ctrlDevice" else 45) as r:
                j = json.load(r)
            break
        except OSError:
            if n == tries - 1:
                raise
            time.sleep(5)
    if j.get("err") != 0:
        raise SystemExit(f"{action}: {j.get('err')} {j.get('desc')}")
    return j["dat"]

def walk(x):
    if isinstance(x, dict):
        name = x.get("par") or x.get("title")
        if name and "val" in x:
            yield {"n": str(name), "v": x["val"], "u": x.get("unit") or ""}
        x = list(x.values())
    if isinstance(x, list):
        for i in x:
            yield from walk(i)

def kind(label):
    s = "".join(c for c in label.lower() if c.isalpha())
    if "sbu" in s or "solarbat" in s: return "SBU"
    if "sub" in s or "solarutility" in s: return "SUB"
    return None

auth = None
auth = api("authSource", usr=USER, source=1, **{"company-key": KEY})
d = api("webQueryDeviceEs", page=0, pagesize=10)["device"][0]
dev = {k: d[k] for k in ("pn", "sn", "devcode", "devaddr")}
data = list(walk(api("querySPDeviceLastData", i18n="en_US", **dev)))

field = next((f for f in api("queryDeviceCtrlField", i18n="en_US", **dev)["field"]
              if "output" in f["name"].lower() and "priority" in f["name"].lower()), None)
if not field:
    raise SystemExit("Output priority setting not found: nothing changed")
keys = {kind(i["val"]): i["key"] for i in field["item"] if kind(i["val"])}
print("Options:", [i["val"] for i in field["item"]])
try:
    current = kind(str(api("queryDeviceCtrlValue", i18n="en_US", id=field["id"], **dev).get("val", "")))
except (OSError, SystemExit) as e:  # inverter slow to answer
    print("Current mode read failed:", e)
    current = next((kind(str(r["v"])) for r in data
                    if "output" in r["n"].lower() and "priority" in r["n"].lower()), None)

for action in ("webQueryDeviceEnergyFlowEs", "queryDeviceParsEs"):  # solar / load watts
    try:
        extra = list(walk(api(action, i18n="en_US", **dev)))
        print(action, [(r["n"], r["v"], r["u"]) for r in extra if "power" in r["n"].lower()])
        data += extra
    except (OSError, SystemExit) as e:
        print(action, "failed:", e)

soc = None
for r in data:
    n = r["n"].lower()
    if ("soc" in n.split() or "capacity" in n) and ("batt" in n or "soc" in n):
        try:
            v = float(r["v"])
            if 0 < v <= 100: soc = v
        except ValueError:
            pass

try:
    state = json.load(open("prev.json"))["state"]
except Exception:
    state = {}
now = datetime.now(PKT)
mins = now.hour * 60 + now.minute
night = mins >= 23 * 60 or mins < 7 * 60

if CMD in ("SBU", "SUB"):  # manual, held until next 07:00 / 23:00
    times = [(now + timedelta(days=a)).replace(hour=h, minute=m, second=0, microsecond=0)
             for a in (0, 1) for h, m in ((7, 0), (23, 0))]
    state["hold"] = {"mode": CMD, "until": min(t for t in times if t > now).timestamp()}
elif CMD == "auto":
    state.pop("hold", None)

hold = state.get("hold")
if hold and hold["until"] <= time.time():
    hold = state.pop("hold") and None

if hold: want, why = hold["mode"], "Manual button"
elif night: want, why = "SUB", "Night: saving battery"
elif soc is None: want, why = None, "Battery % not available: no change"
elif soc >= LIMIT: want, why = "SBU", "Day: battery 42% or more"
else: want, why = "SUB", "Day: battery below 42%"

if want == "SBU" and (soc is None or soc < LIMIT):
    want, why = "SUB", "Battery protection (below 42% or unknown)"

current = current or state.get("sent")
wait = want == "SBU" and not hold and time.time() - state.get("last", 0) < RETRY
if wait and want != current:
    why += f" (SBU ke liye {(RETRY - (time.time() - state['last'])) / 60:.0f} min intezar)"
if want and want != current and not wait:
    if want not in keys:
        why = "Mode names not recognised: no change"
    elif LIVE:
        try:
            api("ctrlDevice", i18n="en_US", id=field["id"], val=keys[want], **dev)
            print(f"SWITCH {current} -> {want}: {why} | battery {soc}%")
            state["sent"] = current = want
            state["last"] = time.time()
        except (OSError, SystemExit) as e:
            state.pop("sent", None)  # inverter mode unknown, so send again if unreadable
            why += " (command not confirmed, will check again)"
            print("Switch failed:", e)
    else:
        why += f" (test mode: would set {want})"

hide = ("serial", "sn", "pn", "number")
data = [r for r in data if not any(w in r["n"].lower().split() for w in hide)]
json.dump({"time": time.time(), "mode": current, "why": why, "soc": soc,
           "live": LIVE, "state": state, "data": data}, open("data.json", "w"))
print(current, soc, why)
