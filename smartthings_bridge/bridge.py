#!/usr/bin/env python3
"""
SmartThings -> MQTT bridge (Home Assistant add-on).

Controls a Samsung oven (monitoring) and robot vacuum (monitor + control)
through the SmartThings cloud API v1, using the SmartThings CLI OAuth client
(controller:stCli). No paid SmartThings API plan is required.

Auth: the add-on is seeded once with the refreshToken taken from the CLI's
credentials.json (produced by `smartthings devices` on a PC). It refreshes the
access token automatically and persists the rotating refresh token to /data,
so restarts survive without re-login.
"""

import json
import logging
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import paho.mqtt.client as mqtt

# --------------------------------------------------------------------------
# Constants (SmartThings CLI public OAuth client)
# --------------------------------------------------------------------------
CLIENT_ID = "d18cf96e-c626-4433-bf51-ddbb10c5d1ed"
TOKEN_URL = "https://auth-global.api.smartthings.com/oauth/token"
API_BASE = "https://api.smartthings.com/v1"

DATA_DIR = "/data"
OPTIONS_PATH = os.path.join(DATA_DIR, "options.json")
TOKEN_STORE = os.path.join(DATA_DIR, "token.json")

# --------------------------------------------------------------------------
# Vacuum command mapping  <-- EDIT HERE if a command does not work
# Each entry is a list of SmartThings commands sent to the vacuum device.
# --------------------------------------------------------------------------
VACUUM_COMMANDS = {
    "start": [{"component": "main", "capability": "robotCleanerCleaningMode",
               "command": "setRobotCleanerCleaningMode", "arguments": ["auto"]}],
    "stop": [{"component": "main", "capability": "robotCleanerCleaningMode",
              "command": "setRobotCleanerCleaningMode", "arguments": ["stop"]}],
    "pause": [{"component": "main", "capability": "robotCleanerMovement",
               "command": "setRobotCleanerMovement", "arguments": ["pause"]}],
    "return_to_base": [{"component": "main", "capability": "robotCleanerMovement",
                        "command": "setRobotCleanerMovement", "arguments": ["homing"]}],
}

# operatingState (samsungce.robotCleanerOperatingState) -> HA vacuum state
VAC_STATE_MAP = {
    "charged": "docked", "charging": "docked", "chargingForRemainingJob": "docked",
    "homing": "returning",
    "cleaning": "cleaning", "moving": "cleaning", "exploring": "cleaning",
    "monitoring": "cleaning", "patrol": "cleaning", "emitDust": "cleaning",
    "paused": "paused",
    "idle": "idle", "powerSaving": "idle",
    "error": "error",
}

# --------------------------------------------------------------------------
# Options
# --------------------------------------------------------------------------
with open(OPTIONS_PATH) as _f:
    OPTS = json.load(_f)

POLL = max(10, int(OPTS.get("poll_interval", 30)))
OVEN_ID = (OPTS.get("oven_device_id") or "").strip()
VAC_ID = (OPTS.get("vacuum_device_id") or "").strip()
DISC = (OPTS.get("discovery_prefix") or "homeassistant").strip()
SEED_RT = (OPTS.get("refresh_token") or "").strip()
LOG_LEVEL = (OPTS.get("log_level") or "info").upper()

logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.INFO),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("stbridge")

BASE_TOPIC = "stbridge"
AVAIL_TOPIC = f"{BASE_TOPIC}/status"

# --------------------------------------------------------------------------
# Token management
# --------------------------------------------------------------------------
_tok_lock = threading.Lock()
_access_token = None
_access_expiry = 0.0


def _stored_refresh_token():
    if os.path.exists(TOKEN_STORE):
        try:
            with open(TOKEN_STORE) as f:
                rt = json.load(f).get("refresh_token")
                if rt:
                    return rt
        except Exception:
            pass
    return None


def _save_refresh_token(rt):
    tmp = TOKEN_STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"refresh_token": rt}, f)
    os.replace(tmp, TOKEN_STORE)


def _try_refresh(rt):
    """POST the refresh grant. Returns parsed body or raises urllib HTTPError."""
    data = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "client_id": CLIENT_ID,
        "refresh_token": rt,
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def refresh_access_token():
    global _access_token, _access_expiry
    # Prefer the rotating token in /data; fall back to the seeded option token.
    candidates = []
    stored = _stored_refresh_token()
    if stored:
        candidates.append(("stored", stored))
    if SEED_RT and SEED_RT not in [c[1] for c in candidates]:
        candidates.append(("seed", SEED_RT))
    if not candidates:
        raise RuntimeError("No refresh token. Put the refreshToken from "
                           "credentials.json into the add-on option 'refresh_token'.")

    last_err = None
    for source, rt in candidates:
        try:
            body = _try_refresh(rt)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")
            last_err = RuntimeError(f"Token refresh failed ({source}) {e.code}: {msg}")
            log.warning("%s", last_err)
            continue
        _access_token = body["access_token"]
        _access_expiry = time.time() + int(body.get("expires_in", 300)) - 60
        new_rt = body.get("refresh_token")
        if new_rt:
            _save_refresh_token(new_rt)
        log.info("Access token refreshed via %s (expires in %ss)",
                 source, body.get("expires_in"))
        return _access_token
    raise last_err or RuntimeError("Token refresh failed")


def get_token():
    with _tok_lock:
        if _access_token is None or time.time() >= _access_expiry:
            refresh_access_token()
        return _access_token


def _force_refresh():
    with _tok_lock:
        refresh_access_token()


# --------------------------------------------------------------------------
# SmartThings API helpers
# --------------------------------------------------------------------------
def _api(method, path, body=None, _retry=True):
    url = API_BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + get_token())
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        if e.code == 401 and _retry:
            log.info("401 from API, refreshing token and retrying")
            _force_refresh()
            return _api(method, path, body, _retry=False)
        msg = e.read().decode(errors="replace")
        raise RuntimeError(f"API {method} {path} -> {e.code}: {msg}")


def get_status(device_id):
    return _api("GET", f"/devices/{device_id}/status")


def send_commands(device_id, commands):
    return _api("POST", f"/devices/{device_id}/commands", {"commands": commands})


def cval(status, capability, attribute, component="main", default=None):
    try:
        return status["components"][component][capability][attribute]["value"]
    except (KeyError, TypeError):
        return default


# --------------------------------------------------------------------------
# MQTT
# --------------------------------------------------------------------------
def mqtt_config():
    token = os.environ.get("SUPERVISOR_TOKEN")
    req = urllib.request.Request("http://supervisor/services/mqtt", method="GET")
    req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)["data"]


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smartthings_bridge")


def on_connect(cl, userdata, flags, reason_code, properties):
    log.info("MQTT connected (%s)", reason_code)
    cl.publish(AVAIL_TOPIC, "online", retain=True)
    publish_discovery()
    if VAC_ID:
        cl.subscribe(f"{BASE_TOPIC}/vacuum/command")


def on_message(cl, userdata, msg):
    payload = msg.payload.decode(errors="replace").strip()
    log.info("Command on %s: %s", msg.topic, payload)
    if msg.topic == f"{BASE_TOPIC}/vacuum/command" and VAC_ID:
        cmds = VACUUM_COMMANDS.get(payload)
        if not cmds:
            log.warning("Unknown vacuum command: %s", payload)
            return
        try:
            send_commands(VAC_ID, cmds)
            log.info("Sent vacuum command '%s'", payload)
        except Exception as e:
            log.error("Vacuum command '%s' failed: %s", payload, e)
        # refresh state soon after a command
        threading.Timer(3.0, poll_vacuum).start()


client.on_connect = on_connect
client.on_message = on_message


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
def _dev(ident, name, model):
    return {"identifiers": [ident], "name": name,
            "manufacturer": "Samsung (SmartThings bridge)", "model": model}


def _pub_cfg(topic, cfg):
    client.publish(topic, json.dumps(cfg), retain=True)


def publish_discovery():
    if OVEN_ID:
        dev = _dev("st_oven", "Духовка Samsung", "oven")
        avail = [{"topic": AVAIL_TOPIC}]
        sensors = [
            ("machine_state", "Состояние", "machine_state", None, None),
            ("job_state", "Задание", "job_state", None, None),
            ("oven_mode", "Режим", "oven_mode", None, None),
            ("completion_time", "Завершение", "completion_time", "timestamp", None),
            ("progress", "Прогресс", "progress", None, "%"),
            ("temperature", "Температура", "temperature", "temperature", "°C"),
            ("setpoint", "Уставка", "setpoint", "temperature", "°C"),
        ]
        for oid, nm, key, dclass, unit in sensors:
            cfg = {
                "name": nm,
                "unique_id": f"st_oven_{oid}",
                "state_topic": f"{BASE_TOPIC}/oven/state",
                "value_template": "{{ value_json.%s }}" % key,
                "availability": avail,
                "device": dev,
            }
            if dclass:
                cfg["device_class"] = dclass
            if unit:
                cfg["unit_of_measurement"] = unit
            _pub_cfg(f"{DISC}/sensor/st_oven/{oid}/config", cfg)
        # door
        _pub_cfg(f"{DISC}/binary_sensor/st_oven/door/config", {
            "name": "Дверца",
            "unique_id": "st_oven_door",
            "state_topic": f"{BASE_TOPIC}/oven/state",
            "value_template": "{{ value_json.door }}",
            "payload_on": "open", "payload_off": "closed",
            "device_class": "door",
            "availability": avail, "device": dev,
        })

    if VAC_ID:
        dev = _dev("st_vacuum", "Робот-пылесос Samsung", "robot vacuum")
        avail = [{"topic": AVAIL_TOPIC}]
        _pub_cfg(f"{DISC}/vacuum/st_vacuum/config", {
            "name": "Робот-пылесос",
            "unique_id": "st_vacuum",
            "schema": "state",
            "supported_features": ["start", "stop", "pause", "return_home", "battery", "status"],
            "state_topic": f"{BASE_TOPIC}/vacuum/state",
            "command_topic": f"{BASE_TOPIC}/vacuum/command",
            "availability": avail, "device": dev,
        })
        # extra sensors
        for oid, nm, key, unit in [
            ("battery", "Заряд", "battery_level", "%"),
            ("operating_state", "Операция", "operating_state", None),
            ("cleaning_mode", "Режим уборки", "cleaning_mode", None),
        ]:
            cfg = {
                "name": nm, "unique_id": f"st_vacuum_{oid}",
                "state_topic": f"{BASE_TOPIC}/vacuum/state",
                "value_template": "{{ value_json.%s }}" % key,
                "availability": avail, "device": dev,
            }
            if oid == "battery":
                cfg["device_class"] = "battery"
            if unit:
                cfg["unit_of_measurement"] = unit
            _pub_cfg(f"{DISC}/sensor/st_vacuum/{oid}/config", cfg)


# --------------------------------------------------------------------------
# Polling
# --------------------------------------------------------------------------
def poll_oven():
    if not OVEN_ID:
        return
    try:
        st = get_status(OVEN_ID)
    except Exception as e:
        log.error("Oven status failed: %s", e)
        return
    mode = cval(st, "samsungce.ovenMode", "ovenMode") or cval(st, "ovenMode", "ovenMode")
    payload = {
        "machine_state": cval(st, "ovenOperatingState", "machineState"),
        "job_state": cval(st, "ovenOperatingState", "ovenJobState"),
        "oven_mode": mode,
        "completion_time": cval(st, "ovenOperatingState", "completionTime"),
        "progress": cval(st, "ovenOperatingState", "progress"),
        "temperature": cval(st, "temperatureMeasurement", "temperature"),
        "setpoint": cval(st, "ovenSetpoint", "ovenSetpoint"),
        "door": cval(st, "samsungce.doorState", "doorState") or cval(st, "doorState", "doorState"),
    }
    client.publish(f"{BASE_TOPIC}/oven/state", json.dumps(payload), retain=True)
    log.debug("Oven: %s", payload)


def poll_vacuum():
    if not VAC_ID:
        return
    try:
        st = get_status(VAC_ID)
    except Exception as e:
        log.error("Vacuum status failed: %s", e)
        return
    op = (cval(st, "samsungce.robotCleanerOperatingState", "operatingState")
          or cval(st, "robotCleanerMovement", "robotCleanerMovement"))
    ha_state = VAC_STATE_MAP.get(op, "idle")
    battery = cval(st, "battery", "battery")
    clean_mode = (cval(st, "samsungce.robotCleanerCleaningMode", "cleaningMode")
                  or cval(st, "robotCleanerCleaningMode", "robotCleanerCleaningMode"))
    payload = {
        "state": ha_state,
        "battery_level": battery,
        "operating_state": op,
        "cleaning_mode": clean_mode,
    }
    client.publish(f"{BASE_TOPIC}/vacuum/state", json.dumps(payload), retain=True)
    log.debug("Vacuum: %s", payload)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    # Validate token up front (clear error in the log if seeding is wrong).
    try:
        get_token()
    except Exception as e:
        log.error("Startup token error: %s", e)

    cfg = mqtt_config()
    host = cfg["host"]
    port = int(cfg["port"])
    if cfg.get("username"):
        client.username_pw_set(cfg["username"], cfg.get("password"))
    if str(cfg.get("ssl", False)).lower() in ("true", "1"):
        client.tls_set(cert_reqs=ssl.CERT_NONE)
        client.tls_insecure_set(True)
    client.will_set(AVAIL_TOPIC, "offline", retain=True)
    log.info("Connecting to MQTT %s:%s", host, port)
    client.connect(host, port, keepalive=60)
    client.loop_start()

    try:
        while True:
            poll_oven()
            poll_vacuum()
            time.sleep(POLL)
    except KeyboardInterrupt:
        pass
    finally:
        client.publish(AVAIL_TOPIC, "offline", retain=True)
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
