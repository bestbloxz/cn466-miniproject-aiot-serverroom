import json
import re
import time

import httpx

INTENTS = ("status", "set_threshold", "mute_alarm", "set_interval", "locate", "none")
METRICS = ("temperature_c", "humidity_pct", "vibration_g")

# Accepted alarm-limit range for each metric, in the metric's own unit (degC, %RH, g).
THRESHOLD_LIMITS = {
    "temperature_c": (0.0, 50.0),
    "humidity_pct": (0.0, 100.0),
    "vibration_g": (0.01, 4.0),
}
# Interval and locate limits match firmware/src/main.cpp, so the user gets the error here
# instead of a refused ack from the board.
INTERVAL_LIMITS = (2, 60)
LOCATE_LIMITS = (1, 60)
MUTE_LIMITS = (0, 240)
LOCATE_DEFAULT_S = 10

# Ollama constrains generation to this schema, so the model can only emit these fields.
# The values still go through validate_command(): the schema checks shape, not meaning.
COMMAND_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": list(INTENTS)},
        "metric": {"type": "string", "enum": list(METRICS)},
        "bound": {"type": "string", "enum": ["high", "low"]},
        "value": {"type": "number"},
        "minutes": {"type": "integer"},
        "seconds": {"type": "integer"},
    },
    "required": ["intent"],
}

SYSTEM_PROMPT = """You turn a server-room operator's chat message into one JSON command for a monitoring gateway.

Intents:
- status: asks for current readings, alarms, limits, or whether the rack is online.
- set_threshold: changes an alarm limit to a new number. metric is temperature_c (degrees C), humidity_pct (%RH) or vibration_g (g). bound is "high" or "low". vibration_g only has a high limit. value is the new limit.
- mute_alarm: stops alert messages. minutes is how long; 0 means turn alerts back on.
- set_interval: changes how often the sensor reports. seconds is the new period.
- locate: blinks the rack's LED so someone can find it. Include seconds only if the user said how long.
- none: anything else, including requests to remove, disable, delete or reset limits, and any action not listed above.

Never invent a number the user did not state or clearly imply. Leave a field out if it is unknown.
Convert time to the field's unit, e.g. "half an hour" -> minutes 30, "report every minute" -> seconds 60.

Examples:
"how hot is it in there?" -> {"intent":"status"}
"alert me if it gets above 30 degrees" -> {"intent":"set_threshold","metric":"temperature_c","bound":"high","value":30}
"humidity should not drop under 35%" -> {"intent":"set_threshold","metric":"humidity_pct","bound":"low","value":35}
"silence the alarms for 2 hours" -> {"intent":"mute_alarm","minutes":120}
"which box is it? flash the light" -> {"intent":"locate"}
"send data every 10 s" -> {"intent":"set_interval","seconds":10}
"write me a poem" -> {"intent":"none"}"""


async def ask_llm(text, ollama_url, model):
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "stream": False,
        "format": COMMAND_SCHEMA,
        # Thinking only adds CPU time for a one-line JSON answer.
        "think": False,
        # Keep the model in RAM between chat messages; reloading it costs seconds on CPU.
        "keep_alive": "30m",
        "options": {"temperature": 0},
    }
    async with httpx.AsyncClient(timeout=60) as client:
        res = await client.post(f"{ollama_url}/api/chat", json=payload)
        res.raise_for_status()
    return json.loads(res.json()["message"]["content"])


def parse_rules(text):
    """Keyword fallback for when the LLM is unavailable. English only, deliberately simple."""
    t = text.lower()
    match = re.search(r"\d+(?:\.\d+)?", t)
    number = float(match.group()) if match else None

    if re.search(r"\bunmute\b|\bresume alerts?\b", t):
        return {"intent": "mute_alarm", "minutes": 0}
    if re.search(r"\b(mute|silence|snooze)\b", t):
        command = {"intent": "mute_alarm"}
        if number is not None:
            command["minutes"] = int(number)
        return command
    if re.search(r"\b(locate|blink|identify|find)\b", t):
        command = {"intent": "locate"}
        if number is not None:
            command["seconds"] = int(number)
        return command
    if re.search(r"\b(interval|every)\b", t) and number is not None:
        return {"intent": "set_interval", "seconds": int(number)}

    metric = None
    if re.search(r"\btemp", t):
        metric = "temperature_c"
    elif re.search(r"\bhumid", t):
        metric = "humidity_pct"
    elif re.search(r"\b(vibrat|shock)", t):
        metric = "vibration_g"
    bound = None
    if re.search(r"\b(high|above|over|max|upper)\b", t):
        bound = "high"
    elif re.search(r"\b(low|below|under|min|lower)\b", t):
        bound = "low"
    if metric and bound and number is not None:
        return {"intent": "set_threshold", "metric": metric, "bound": bound, "value": number}

    if metric or re.search(r"\b(status|now|current|readings?|how)\b", t):
        return {"intent": "status"}
    return {"intent": "none"}


async def translate(text, ollama_url, model):
    """Turn chat text into an unvalidated command dict, recording how it was produced."""
    start = time.perf_counter()
    try:
        raw = await ask_llm(text, ollama_url, model)
        source, error = "llm", None
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        # Ollama down, timed out, or answered with something that is not JSON: keep working on rules.
        raw = parse_rules(text)
        source, error = "rule_fallback", f"{type(exc).__name__}: {exc}"
    return {
        "raw": raw,
        "source": source,
        "model": model,
        "elapsed_s": time.perf_counter() - start,
        "error": error,
    }


def _int_in_range(value, limits, name):
    low, high = limits
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be a whole number")
    if not low <= value <= high:
        raise ValueError(f"{name} must be {low}..{high}")
    return value


def validate_command(raw):
    """Return a clean command with only the fields its intent needs, or raise ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("command is not a JSON object")
    intent = raw.get("intent")
    if intent not in INTENTS:
        raise ValueError(f"unknown intent {intent!r}")
    if intent in ("status", "none"):
        return {"intent": intent}

    if intent == "set_threshold":
        metric, bound, value = raw.get("metric"), raw.get("bound"), raw.get("value")
        if metric not in METRICS:
            raise ValueError("which metric: temperature_c, humidity_pct or vibration_g?")
        if bound not in ("high", "low"):
            raise ValueError("is this the high or the low limit?")
        if metric == "vibration_g" and bound == "low":
            raise ValueError("vibration only has a high limit")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValueError("missing the new limit value")
        low, high = THRESHOLD_LIMITS[metric]
        if not low <= value <= high:
            raise ValueError(f"{metric} limit must be {low:g}..{high:g}")
        return {"intent": intent, "metric": metric, "bound": bound, "value": float(value)}

    if intent == "mute_alarm":
        if "minutes" not in raw:
            raise ValueError("mute for how many minutes?")
        return {"intent": intent, "minutes": _int_in_range(raw["minutes"], MUTE_LIMITS, "minutes")}

    if intent == "set_interval":
        if "seconds" not in raw:
            raise ValueError("report every how many seconds?")
        return {"intent": intent, "seconds": _int_in_range(raw["seconds"], INTERVAL_LIMITS, "seconds")}

    seconds = raw.get("seconds", LOCATE_DEFAULT_S)
    return {"intent": intent, "seconds": _int_in_range(seconds, LOCATE_LIMITS, "seconds")}
