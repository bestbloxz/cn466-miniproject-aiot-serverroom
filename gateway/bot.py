import asyncio
import itertools
import json
import logging
import os
import time

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import translator

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
# httpx logs every request URL, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("gateway")

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
ALLOWED_CHAT_IDS = {int(x) for x in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if x.strip()}
MQTT_HOST = os.environ.get("MQTT_HOST", "localhost")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:2b")
DEVICE_ID = os.environ.get("DEVICE_ID", "rack-01")

TOPIC = f"cn466/srv/{DEVICE_ID}"
ACK_TIMEOUT_S = 5
# A Yes tapped on an old message must not apply a change the operator has long forgotten.
CONFIRM_TIMEOUT_S = 120

# metric -> (label, unit)
METRIC_INFO = {
    "temperature_c": ("Temperature", "°C"),
    "humidity_pct": ("Humidity", "%RH"),
    "vibration_g": ("Vibration", "g"),
}
# An alarm clears only once the value is back inside the limit by this margin, so a reading
# hovering on the limit does not flood Telegram with alarm/clear pairs.
HYSTERESIS = {"temperature_c": 0.5, "humidity_pct": 2.0, "vibration_g": 0.0}

thresholds = {
    "temperature_c": {"low": 18.0, "high": 27.0},
    "humidity_pct": {"low": 40.0, "high": 60.0},
    "vibration_g": {"high": 0.2},
}

state = {
    "app": None,
    "loop": None,
    "latest": {},
    "latest_at": None,
    "online": None,
    "alarms": set(),
    "muted_until": 0.0,
    "pending_acks": {},
    "pending_confirms": {},
}
command_ids = itertools.count(1)
confirm_ids = itertools.count(1)
alert_lock = asyncio.Lock()

HELP_TEXT = (
    "Ask in plain English, for example:\n"
    "- how is the server room?\n"
    "- alert me if it goes above 30 degrees\n"
    "- mute alerts for 15 minutes\n"
    "- blink the rack LED\n"
    "- report every 10 seconds\n"
    "/status shows readings without using the AI."
)


def limits_text(metric):
    limits = thresholds[metric]
    if "low" in limits:
        return f"{limits['low']:g}-{limits['high']:g}"
    return f"max {limits['high']:g}"


def out_of_range(metric, value, was_active):
    limits = thresholds[metric]
    margin = HYSTERESIS[metric] if was_active else 0.0
    if value > limits["high"] - margin:
        return True
    return "low" in limits and value < limits["low"] + margin


async def send_alert(chat_id, text):
    # Concurrent sends can reach Telegram in any order: an OFFLINE / back online pair raised 11 ms apart
    # once arrived reversed, leaving "OFFLINE" as the latest message for a board that was online.
    # The lock sends one alert at a time; asyncio.Lock wakes waiters first in, first out.
    async with alert_lock:
        await state["app"].bot.send_message(chat_id=chat_id, text=text)


def notify(text):
    log.info("alert: %s", text.replace("\n", " | "))
    if time.time() < state["muted_until"]:
        return
    for chat_id in ALLOWED_CHAT_IDS:
        state["app"].create_task(send_alert(chat_id, text))


async def send_device_command(action, **params):
    """Publish a command and wait for the board's ack. Returns the ack dict, or None on timeout."""
    command_id = next(command_ids)
    future = asyncio.get_running_loop().create_future()
    state["pending_acks"][command_id] = future
    payload = json.dumps({"id": command_id, "action": action, **params})
    mqttc.publish(f"{TOPIC}/cmd", payload)
    log.info("cmd -> %s", payload)
    try:
        return await asyncio.wait_for(future, ACK_TIMEOUT_S)
    except asyncio.TimeoutError:
        return None
    finally:
        state["pending_acks"].pop(command_id, None)


async def sync_alarm_led():
    on = bool(state["alarms"])
    ack = await send_device_command("alarm", on=on)
    if ack is None:
        log.warning("board did not ack alarm=%s", on)


def refresh_alarms():
    was_alarm = bool(state["alarms"])
    lines = []
    for metric, (label, unit) in METRIC_INFO.items():
        value = state["latest"].get(metric)
        if value is None:
            continue
        was_active = metric in state["alarms"]
        active = out_of_range(metric, value, was_active)
        if active and not was_active:
            state["alarms"].add(metric)
            lines.append(f"ALARM {DEVICE_ID}: {label} {value:g} {unit} (limits {limits_text(metric)})")
        elif was_active and not active:
            state["alarms"].discard(metric)
            lines.append(f"Cleared {DEVICE_ID}: {label} back to {value:g} {unit}")
    if lines:
        notify("\n".join(lines))
    if bool(state["alarms"]) != was_alarm:
        state["app"].create_task(sync_alarm_led())


def handle_telemetry(data):
    # Keep only numeric fields: this is untrusted input from the network.
    state["latest"] = {k: v for k, v in data.items()
                       if isinstance(v, (int, float)) and not isinstance(v, bool)}
    state["latest_at"] = time.time()
    refresh_alarms()


def handle_ack(data):
    future = state["pending_acks"].get(data.get("id"))
    if future is not None and not future.done():
        future.set_result(data)


def handle_status(text, retained):
    # Anyone on the LAN can publish here; a stray payload must not fake an outage.
    if text not in ("online", "offline"):
        log.warning("ignoring unknown status %r", text)
        return
    state["online"] = text == "online"
    if state["online"]:
        # Either side may have restarted, so the board's LED and our alarm state can disagree.
        state["app"].create_task(sync_alarm_led())
    # A retained status is the broker replaying old news when the gateway (re)connects.
    if retained:
        return
    if state["online"]:
        notify(f"{DEVICE_ID} is back online.")
    else:
        notify(f"{DEVICE_ID} is OFFLINE (lost power or network).")


def handle_mqtt(topic, payload, retained):
    kind = topic.rsplit("/", 1)[-1]
    if kind == "status":
        handle_status(payload.decode(errors="replace"), retained)
        return
    try:
        data = json.loads(payload)
    except ValueError:
        log.warning("ignoring non-JSON message on %s", topic)
        return
    if not isinstance(data, dict):
        log.warning("ignoring non-object JSON on %s", topic)
        return
    if kind == "telemetry":
        handle_telemetry(data)
    elif kind == "ack":
        handle_ack(data)


def on_connect(client, userdata, flags, reason_code, properties):
    log.info("MQTT connected: %s", reason_code)
    client.subscribe([(f"{TOPIC}/telemetry", 0), (f"{TOPIC}/ack", 0), (f"{TOPIC}/status", 0)])


def on_message(client, userdata, msg):
    # paho runs this on its own thread; hand off so all state changes happen on the bot's event loop.
    state["loop"].call_soon_threadsafe(handle_mqtt, msg.topic, msg.payload, msg.retain)


mqttc = mqtt.Client(CallbackAPIVersion.VERSION2)
mqttc.on_connect = on_connect
mqttc.on_message = on_message


def status_text():
    if state["latest_at"] is None:
        return f"{DEVICE_ID}: no readings received yet."
    online = {True: "online", False: "OFFLINE", None: "unknown"}[state["online"]]
    age = time.time() - state["latest_at"]
    lines = [f"{DEVICE_ID}: {online}, last reading {age:.0f} s ago"]
    latest = state["latest"]
    for metric, (label, unit) in METRIC_INFO.items():
        if metric in latest:
            flag = "  ALARM" if metric in state["alarms"] else ""
            lines.append(f"{label}: {latest[metric]:g} {unit} (limits {limits_text(metric)}){flag}")
        else:
            lines.append(f"{label}: no data")
    if "pressure_hpa" in latest:
        lines.append(f"Pressure: {latest['pressure_hpa']:g} hPa")
    if "interval_s" in latest:
        lines.append(f"Report every {latest['interval_s']:g} s, Wi-Fi {latest.get('rssi_dbm', 0):g} dBm")
    muted_s = state["muted_until"] - time.time()
    lines.append(f"Alerts: muted for {muted_s / 60:.0f} more min" if muted_s > 0 else "Alerts: on")
    return "\n".join(lines)


def set_threshold(metric, bound, value):
    label, unit = METRIC_INFO[metric]
    limits = thresholds[metric]
    if bound == "high" and "low" in limits and value <= limits["low"]:
        return f"Rejected: high limit must be above the low limit ({limits['low']:g} {unit})."
    if bound == "low" and value >= limits["high"]:
        return f"Rejected: low limit must be below the high limit ({limits['high']:g} {unit})."
    limits[bound] = value
    refresh_alarms()
    return f"OK: {label} {bound} limit is now {value:g} {unit}."


async def execute(command):
    intent = command["intent"]
    if intent == "status":
        return status_text()
    if intent == "set_threshold":
        return set_threshold(command["metric"], command["bound"], command["value"])
    if intent == "mute_alarm":
        state["muted_until"] = time.time() + command["minutes"] * 60
        if command["minutes"] == 0:
            return "OK: alerts are on again."
        return f"OK: Telegram alerts muted for {command['minutes']} min. The rack LED still shows alarms."
    if intent in ("set_interval", "locate"):
        ack = await send_device_command(intent, seconds=command["seconds"])
        if ack is None:
            return f"No confirmation from {DEVICE_ID} within {ACK_TIMEOUT_S} s. Is it online?"
        verdict = "Confirmed" if ack.get("ok") else "Refused"
        return f"{verdict} by {DEVICE_ID}: {ack.get('detail')}"
    return HELP_TEXT


def needs_confirmation(command):
    # These can hide a real alarm. The benchmark showed small models turning "disable the warning"
    # into a valid limit change, so a human approves them before they run.
    return command["intent"] == "set_threshold" or (
        command["intent"] == "mute_alarm" and command["minutes"] > 0)


def describe(command):
    if command["intent"] == "set_threshold":
        label, unit = METRIC_INFO[command["metric"]]
        return f"Set {label} {command['bound']} limit to {command['value']:g} {unit}?"
    return f"Mute Telegram alerts for {command['minutes']} min?"


def trace_text(result):
    if result["source"] == "llm":
        head = f"AI ({result['model']}, {result['elapsed_s']:.1f} s) understood:"
    else:
        head = f"AI unavailable ({result['error']}), keyword rules understood:"
    return f"{head}\n{json.dumps(result['raw'])}"


async def reject_unknown_chat(update: Update):
    chat_id = update.effective_chat.id
    log.warning("rejected chat %s", chat_id)
    await update.effective_message.reply_text(
        f"This chat is not allowed to control {DEVICE_ID}. "
        f"Ask the admin to add {chat_id} to ALLOWED_CHAT_IDS."
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id not in ALLOWED_CHAT_IDS:
        await reject_unknown_chat(update)
        return
    await update.effective_message.reply_text(f"Server-room assistant for {DEVICE_ID}.\n\n{HELP_TEXT}")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id not in ALLOWED_CHAT_IDS:
        await reject_unknown_chat(update)
        return
    await update.effective_message.reply_text(status_text())


async def chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.id not in ALLOWED_CHAT_IDS:
        await reject_unknown_chat(update)
        return
    # The model takes a few seconds on CPU; show "typing..." so the chat does not look stuck.
    await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
    result = await translator.translate(update.effective_message.text, OLLAMA_URL, OLLAMA_MODEL)
    log.info("chat %r -> %s %s", update.effective_message.text, result["source"], result["raw"])
    trace = trace_text(result)
    try:
        command = translator.validate_command(result["raw"])
    except ValueError as exc:
        await update.effective_message.reply_text(f"{trace}\n\nRejected by gateway: {exc}")
        return
    if needs_confirmation(command):
        confirm_id = next(confirm_ids)
        state["pending_confirms"][confirm_id] = (command, time.time())
        buttons = InlineKeyboardMarkup([[
            InlineKeyboardButton("Yes", callback_data=f"yes:{confirm_id}"),
            InlineKeyboardButton("No", callback_data=f"no:{confirm_id}"),
        ]])
        await update.effective_message.reply_text(f"{trace}\n\n{describe(command)}", reply_markup=buttons)
        return
    await update.effective_message.reply_text(f"{trace}\n\n{await execute(command)}")


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if update.effective_chat.id not in ALLOWED_CHAT_IDS:
        return
    answer, _, confirm_id = query.data.partition(":")
    pending = state["pending_confirms"].pop(int(confirm_id), None) if confirm_id.isdigit() else None
    if pending is None or time.time() - pending[1] > CONFIRM_TIMEOUT_S:
        result = "Expired, nothing changed. Send the request again."
    elif answer == "yes":
        result = await execute(pending[0])
    else:
        result = "Cancelled, nothing changed."
    log.info("confirm %s -> %s", query.data, result)
    # Replacing the text also removes the buttons, so the same request cannot be approved twice.
    await query.edit_message_text(f"{query.message.text}\n\n{result}")


async def post_init(application):
    state["app"] = application
    state["loop"] = asyncio.get_running_loop()
    if not ALLOWED_CHAT_IDS:
        log.warning("ALLOWED_CHAT_IDS is empty: every chat will be rejected and alerts go nowhere")
    mqttc.connect_async(MQTT_HOST, 1883, 60)
    mqttc.loop_start()


async def post_shutdown(application):
    mqttc.disconnect()
    mqttc.loop_stop()


if __name__ == '__main__':
    application = (ApplicationBuilder().token(TELEGRAM_TOKEN)
                   .post_init(post_init).post_shutdown(post_shutdown).build())
    application.add_handler(CommandHandler('start', start))
    application.add_handler(CommandHandler('status', status))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    application.add_handler(CallbackQueryHandler(confirm))
    application.run_polling()
