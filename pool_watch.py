"""Desert Disco pool watch.

Logs into Pentair IntelliCenter (intellicenter2.com) with a separate guest
login, reads the pool, spa, heater, pump and air readings, and sends phone
alerts through the free ntfy app. GitHub Actions runs it every 15 minutes.

Settings you can change are right below.
"""

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------- settings
DAILY_REPORT_HOUR = 8          # 8 = 8 am Phoenix time
SPA_TOO_HOT_F = 104            # alert when the spa is above this
SPA_HEAT_LIMIT_HOURS = 4       # alert when the spa has been heating this long
FAILS_BEFORE_WARNING = 3       # failed checks in a row before "can't read Pentair"
OFFLINE_CHECKS = 2             # silent checks in a row before "controller offline"
TIMEZONE = "America/Phoenix"
PROPERTY = "Desert Disco"
# --------------------------------------------------------------------------

USER_POOL_ID = "us-west-2_lbiduhSwD"
CLIENT_ID = "3de110o697faq7avdchtf07h4v"
INSTALLATION_ID = os.environ.get("INSTALLATION_ID") or "254106"
WS_URL = "wss://prod-api.intellicenter.com/client?id={id}&access-token={token}"

EMAIL = os.environ.get("PENTAIR_EMAIL", "").strip()
PASSWORD = os.environ.get("PENTAIR_PASSWORD", "")
TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
STATE_FILE = os.environ.get("STATE_FILE", "state/state.json")
MANUAL_RUN = os.environ.get("EVENT_NAME") == "workflow_dispatch"

TZ = ZoneInfo(TIMEZONE)


class ControllerSilent(Exception):
    """Logged in, but the pool controller did not answer."""


# ------------------------------------------------------------------ helpers
def notify(title, message, priority="default", tags=""):
    print(f"ALERT: {title}: {message}")
    if not TOPIC:
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Tags": tags},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=20).read()
    except Exception as err:  # never let a failed alert crash the run
        print(f"ntfy send failed: {err}")


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1)


def as_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ pentair
def get_token():
    from pycognito import Cognito

    user = Cognito(USER_POOL_ID, CLIENT_ID, username=EMAIL)
    user.authenticate(password=PASSWORD)
    return user.access_token


def query_controller(token):
    from websockets.sync.client import connect

    request = {
        "command": "GETPARAMLIST",
        "condition": "",
        "messageID": "poolwatch",
        "objectList": [
            {"objnam": "INCR", "keys": ["SNAME", "OBJTYP", "SUBTYP", "STATUS",
                                        "TEMP", "LSTTMP", "HTMODE", "HTSRC",
                                        "LOTMP", "RPM", "PWR", "PROBE"]},
        ],
    }
    url = WS_URL.format(id=INSTALLATION_ID, token=token)
    objects = []
    with connect(url, origin="https://intellicenter2.com",
                 open_timeout=20, close_timeout=5) as ws:
        for cond in ("OBJTYP=BODY", "OBJTYP=PUMP", "OBJTYP=HEATER", "OBJTYP=SENSE"):
            msg = dict(request, condition=cond, messageID=f"poolwatch-{cond}")
            ws.send(json.dumps(msg))
            deadline = time.time() + 20
            while True:
                left = deadline - time.time()
                if left <= 0:
                    raise ControllerSilent(f"no answer for {cond}")
                try:
                    raw = ws.recv(timeout=left)
                except TimeoutError:
                    raise ControllerSilent(f"no answer for {cond}")
                if not raw or not str(raw).strip():
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    continue
                if data.get("messageID") != msg["messageID"]:
                    continue
                if str(data.get("response")) != "200":
                    raise ControllerSilent(f"controller answered {data.get('response')}")
                objects.extend(data.get("objectList") or [])
                break
    return objects


def read_status(objects):
    status = {"bodies": {}, "pumps": {}, "heater_on": False, "air": None}
    for obj in objects:
        p = obj.get("params") or {}
        kind = p.get("OBJTYP") or ""
        if kind == "BODY":
            name = "spa" if p.get("SUBTYP") == "SPA" else "pool"
            on = p.get("STATUS") == "ON"
            live = as_int(p.get("TEMP"))
            last = as_int(p.get("LSTTMP"))
            status["bodies"][name] = {
                "on": on,
                # water only reads true while it is circulating
                "temp": live if on else last,
                "temp_is_live": on,
                "heating": on and p.get("HTMODE") not in (None, "", "0"),
                "set_to": as_int(p.get("LOTMP")),
            }
        elif kind == "PUMP":
            rpm = as_int(p.get("RPM")) or 0
            running = p.get("STATUS") == "10" or rpm > 0
            status["pumps"][p.get("SNAME") or obj.get("objnam")] = {
                "running": running, "rpm": rpm, "watts": as_int(p.get("PWR")),
            }
        elif kind == "HEATER":
            if p.get("STATUS") == "ON":
                status["heater_on"] = True
        elif kind == "SENSE" and p.get("SUBTYP") == "AIR":
            status["air"] = as_int(p.get("PROBE"))
    return status


def summary(status):
    parts = []
    for name in ("pool", "spa"):
        b = status["bodies"].get(name)
        if not b:
            continue
        t = f"{b['temp']}°F" if b["temp"] is not None else "?"
        note = "" if b["temp_is_live"] else " (last reading)"
        state = "heating" if b["heating"] else ("on" if b["on"] else "off")
        parts.append(f"{name.title()} {t}{note}, {state}")
    if status["air"] is not None:
        parts.append(f"Air {status['air']}°F")
    for pname, pump in status["pumps"].items():
        if pump["running"]:
            parts.append(f"Pump {pname} running {pump['rpm']} rpm, {pump['watts']} W")
        else:
            parts.append(f"Pump {pname} off")
    parts.append("Heater " + ("ON" if status["heater_on"] else "off"))
    return "\n".join(parts)


# ------------------------------------------------------------------- checks
def compare(prev, status, state, now):
    title = PROPERTY
    for name in ("pool", "spa"):
        b = status["bodies"].get(name)
        was = (prev.get("bodies") or {}).get(name)
        if not b or not was:
            continue
        if b["heating"] and not was["heating"]:
            t = f" (now {b['temp']}°F, set to {b['set_to']}°F)" if b["temp"] else ""
            notify(f"{title}: {name} heater ON", f"The {name} heater turned on{t}.", tags="fire")
        elif was["heating"] and not b["heating"]:
            t = f" Water is {b['temp']}°F." if b["temp"] else ""
            notify(f"{title}: {name} heater off", f"The {name} heater turned off.{t}")

    if status["heater_on"] != prev.get("heater_on") and "heater_on" in prev:
        if not any(b["heating"] for b in status["bodies"].values()) and \
           not any(b["heating"] for b in (prev.get("bodies") or {}).values()):
            word = "ON" if status["heater_on"] else "off"
            notify(f"{title}: heater {word}", f"The gas heater is now {word}.")

    for pname, pump in status["pumps"].items():
        was = (prev.get("pumps") or {}).get(pname)
        if not was:
            continue
        if pump["running"] and not was["running"]:
            notify(f"{title}: pump started", f"Pump {pname} started ({pump['rpm']} rpm).")
        elif was["running"] and not pump["running"]:
            notify(f"{title}: pump stopped", f"Pump {pname} stopped.")

    spa = status["bodies"].get("spa")
    if spa:
        # spa too hot (only trust live readings)
        if spa["temp_is_live"] and spa["temp"] and spa["temp"] > SPA_TOO_HOT_F:
            if not state.get("spa_hot_alerted"):
                notify(f"{title}: spa too hot",
                       f"Spa is {spa['temp']}°F, over {SPA_TOO_HOT_F}°F.",
                       priority="high", tags="warning")
                state["spa_hot_alerted"] = True
        elif spa["temp"] is not None and spa["temp"] <= SPA_TOO_HOT_F - 1:
            state["spa_hot_alerted"] = False

        # spa heating too long
        if spa["heating"]:
            started = state.get("spa_heat_since") or now.timestamp()
            state["spa_heat_since"] = started
            hours = (now.timestamp() - started) / 3600
            if hours >= SPA_HEAT_LIMIT_HOURS and not state.get("spa_long_alerted"):
                notify(f"{title}: spa heating {hours:.1f} hours",
                       f"The spa has been heating for {hours:.1f} hours. Check it isn't left on.",
                       priority="high", tags="warning")
                state["spa_long_alerted"] = True
        else:
            state["spa_heat_since"] = None
            state["spa_long_alerted"] = False


def main():
    now = datetime.now(TZ)
    state = load_state()
    first_run = "last" not in state

    if not EMAIL or not PASSWORD:
        print("PENTAIR_EMAIL or PENTAIR_PASSWORD secret is missing.")
        notify(f"{PROPERTY}: pool monitor needs setup",
               "The PENTAIR_EMAIL or PENTAIR_PASSWORD secret is missing in GitHub.",
               priority="high")
        return

    try:
        token = get_token()
    except Exception as err:
        fail(state, f"Login to Pentair failed: {type(err).__name__}: {err}")
        save_state(state)
        return

    try:
        objects = query_controller(token)
    except ControllerSilent as err:
        print(f"Controller silent: {err}")
        state["silent"] = state.get("silent", 0) + 1
        state["fails"] = 0
        if state["silent"] >= OFFLINE_CHECKS and not state.get("offline_alerted"):
            notify(f"{PROPERTY}: controller offline",
                   "The pool controller isn't answering. It may have lost Wi-Fi or power.",
                   priority="high", tags="warning")
            state["offline_alerted"] = True
        save_state(state)
        return
    except Exception as err:
        fail(state, f"Reading the pool failed: {type(err).__name__}: {err}")
        save_state(state)
        return

    status = read_status(objects)
    if not status["bodies"]:
        fail(state, "Pentair answered but sent no pool or spa readings.")
        save_state(state)
        return

    # back to normal
    if state.get("offline_alerted"):
        notify(f"{PROPERTY}: controller back online", summary(status))
    if state.get("fail_alerted"):
        notify(f"{PROPERTY}: pool monitor working again", summary(status))
    state.update(silent=0, fails=0, offline_alerted=False, fail_alerted=False)

    if first_run or MANUAL_RUN:
        notify(f"{PROPERTY}: pool monitor is set up", summary(status), tags="white_check_mark")
    else:
        compare(state["last"], status, state, now)

    today = now.strftime("%Y-%m-%d")
    if now.hour >= DAILY_REPORT_HOUR and state.get("report_day") != today:
        if now.hour < DAILY_REPORT_HOUR + 3:  # skip if GitHub was hours late
            notify(f"{PROPERTY}: daily pool report", summary(status), priority="low")
        state["report_day"] = today

    state["last"] = status
    state["checked_at"] = now.isoformat()
    print(summary(status))
    save_state(state)


def fail(state, reason):
    print(reason)
    state["fails"] = state.get("fails", 0) + 1
    if state["fails"] >= FAILS_BEFORE_WARNING and not state.get("fail_alerted"):
        notify(f"{PROPERTY}: can't read Pentair",
               f"The pool monitor failed {state['fails']} checks in a row.\n{reason}",
               priority="high", tags="warning")
        state["fail_alerted"] = True


if __name__ == "__main__":
    try:
        main()
    except Exception as err:  # keep the GitHub run green; alerts carry problems
        print(f"Unexpected error: {type(err).__name__}: {err}")
        sys.exit(0)
