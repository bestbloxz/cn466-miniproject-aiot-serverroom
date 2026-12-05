"""Stand-in for the Cucumber board: same MQTT topics and command handling as firmware/src/main.cpp.

Lets you test the gateway and bot without hardware, e.g. an overheating rack:
    python simulate_board.py --temp 26 --ramp 0.3
"""
import argparse
import json
import random
import time

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

parser = argparse.ArgumentParser()
parser.add_argument("--host", default="localhost", help="MQTT broker host")
parser.add_argument("--device", default="rack-01")
parser.add_argument("--temp", type=float, default=24.0, help="starting temperature, degC")
parser.add_argument("--humidity", type=float, default=50.0, help="starting humidity, %%RH")
parser.add_argument("--ramp", type=float, default=0.0, help="temperature change per report, degC")
args = parser.parse_args()

topic = f"cn466/srv/{args.device}"
board = {"interval_s": 5, "alarm": False}


def handle_command(cmd):
    action, seconds = cmd.get("action"), cmd.get("seconds")
    # Same limits as the firmware.
    if action == "locate":
        seconds = 10 if seconds is None else seconds
        if isinstance(seconds, int) and 1 <= seconds <= 60:
            return True, f"LED blinking for {seconds} s"
        return False, "seconds must be 1..60"
    if action == "set_interval":
        if isinstance(seconds, int) and 2 <= seconds <= 60:
            board["interval_s"] = seconds
            return True, f"telemetry every {seconds} s"
        return False, "seconds must be 2..60"
    if action == "alarm":
        if isinstance(cmd.get("on"), bool):
            board["alarm"] = cmd["on"]
            return True, f"alarm LED {'on' if board['alarm'] else 'off'}"
        return False, "on must be true or false"
    return False, "unknown action"


def on_connect(client, userdata, flags, reason_code, properties):
    print(f"MQTT connected: {reason_code}")
    # Subscribe first, same as the firmware: the gateway sends a command as soon as it sees "online".
    client.subscribe(f"{topic}/cmd")
    client.publish(f"{topic}/status", "online", retain=True)


def on_message(client, userdata, msg):
    try:
        cmd = json.loads(msg.payload)
    except ValueError:
        print("cmd ignored, invalid JSON")
        return
    if not isinstance(cmd, dict) or not isinstance(cmd.get("id"), int):
        print("cmd ignored, missing id")
        return
    ok, detail = handle_command(cmd)
    ack = json.dumps({"id": cmd["id"], "ok": ok, "detail": detail})
    client.publish(f"{topic}/ack", ack)
    print(f"ack: {ack}")


client = mqtt.Client(CallbackAPIVersion.VERSION2)
client.on_connect = on_connect
client.on_message = on_message
# Same last will as the firmware, so stopping the simulator (Ctrl+C) looks like a board going offline.
client.will_set(f"{topic}/status", "offline", retain=True)
client.connect(args.host, 1883, 60)
client.loop_start()

temperature, humidity = args.temp, args.humidity
try:
    while True:
        temperature += args.ramp + random.uniform(-0.05, 0.05)
        humidity += random.uniform(-0.2, 0.2)
        telemetry = {
            "temperature_c": round(temperature, 2),
            "humidity_pct": round(humidity, 2),
            "pressure_hpa": round(1008 + random.uniform(-0.3, 0.3), 2),
            "vibration_g": round(random.uniform(0.0, 0.02), 3),
            "interval_s": board["interval_s"],
            "rssi_dbm": -55,
        }
        client.publish(f"{topic}/telemetry", json.dumps(telemetry))
        print(f"publish: {telemetry}  LED alarm={'on' if board['alarm'] else 'off'}")
        time.sleep(board["interval_s"])
except KeyboardInterrupt:
    pass
finally:
    # A clean disconnect does not trigger the last will, so say goodbye explicitly.
    client.publish(f"{topic}/status", "offline", retain=True).wait_for_publish()
    client.loop_stop()
    client.disconnect()
