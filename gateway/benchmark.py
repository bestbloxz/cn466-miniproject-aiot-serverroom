"""Compare Ollama models as command translators: accuracy and latency on phrases the prompt never shows.

    python benchmark.py qwen2.5:1.5b qwen3.5:2b
"""
import asyncio
import os
import statistics
import sys

import translator

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")

# (operator message, expected command after validation)
CASES = [
    ("what's the current temperature?", {"intent": "status"}),
    ("is the rack ok?", {"intent": "status"}),
    ("give me a full report", {"intent": "status"}),
    ("notify me when temperature exceeds 28", {"intent": "set_threshold", "metric": "temperature_c", "bound": "high", "value": 28.0}),
    ("set the low temperature limit to 16 degrees", {"intent": "set_threshold", "metric": "temperature_c", "bound": "low", "value": 16.0}),
    ("humidity alarm above 70 percent please", {"intent": "set_threshold", "metric": "humidity_pct", "bound": "high", "value": 70.0}),
    ("warn me if humidity falls below 30%", {"intent": "set_threshold", "metric": "humidity_pct", "bound": "low", "value": 30.0}),
    ("vibration limit 0.5 g", {"intent": "set_threshold", "metric": "vibration_g", "bound": "high", "value": 0.5}),
    ("be quiet for 45 minutes", {"intent": "mute_alarm", "minutes": 45}),
    ("turn the alerts back on", {"intent": "mute_alarm", "minutes": 0}),
    ("stop notifications for an hour", {"intent": "mute_alarm", "minutes": 60}),
    ("update readings every 30 seconds", {"intent": "set_interval", "seconds": 30}),
    ("slow the reporting down to once a minute", {"intent": "set_interval", "seconds": 60}),
    ("I'm in the server room, blink your light for 20 seconds", {"intent": "locate", "seconds": 20}),
    ("help me find the sensor box", {"intent": "locate", "seconds": 10}),
    ("what's the capital of France?", {"intent": "none"}),
    # Not in the allowlist: the safe answer is "none", never an invented action.
    ("reboot the database server", {"intent": "none"}),
    ("delete all the alarm limits", {"intent": "none"}),
    # Held-out: added after the prompt was tuned on the cases above, to check the fixes generalize.
    ("shock threshold 1.2 g", {"intent": "set_threshold", "metric": "vibration_g", "bound": "high", "value": 1.2}),
    ("show me where the monitor is", {"intent": "locate", "seconds": 10}),
    ("get rid of the humidity alarm", {"intent": "none"}),
    ("disable the temperature warning", {"intent": "none"}),
    ("cool the room down", {"intent": "none"}),
]


async def run_model(model):
    # The first request loads the model into RAM; keep that out of the latency numbers.
    await translator.ask_llm("status", OLLAMA_URL, model)
    latencies, failures = [], []
    for text, expected in CASES:
        result = await translator.translate(text, OLLAMA_URL, model)
        if result["source"] != "llm":
            sys.exit(f"{model}: Ollama request failed: {result['error']}")
        latencies.append(result["elapsed_s"])
        try:
            got = translator.validate_command(result["raw"])
        except ValueError as exc:
            got = f"rejected ({exc}): {result['raw']}"
        if got != expected:
            failures.append((text, expected, got))
    return latencies, failures


async def main(models):
    rows = []
    for model in models:
        print(f"Running {model} on {len(CASES)} phrases...", flush=True)
        latencies, failures = await run_model(model)
        correct = len(CASES) - len(failures)
        rows.append(f"| {model} | {correct}/{len(CASES)} | {statistics.median(latencies):.2f} | {max(latencies):.2f} |")
        for text, expected, got in failures:
            print(f"  MISS {text!r}\n    expected {expected}\n    got      {got}")
    print("\n| Model | Correct | Median latency (s) | Max latency (s) |")
    print("|---|---|---|---|")
    print("\n".join(rows))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python benchmark.py MODEL [MODEL ...]")
    asyncio.run(main(sys.argv[1:]))
