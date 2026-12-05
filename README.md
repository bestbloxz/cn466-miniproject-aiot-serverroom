# AIoT Server-Room Monitor with a Local LLM

A small, complete AIoT system you can build and take apart in an afternoon. An ESP32 board watches a
server rack (temperature, humidity, vibration). An operator talks to it in plain English through
Telegram. A local LLM turns that text into a command, and ordinary code decides whether the command
is allowed to run.

**Audience:** industry professionals (IT/OT, facilities, embedded engineers) who want to see how to
put an LLM in front of real equipment without letting it drive the equipment directly.

**Author:** Tanadol Sriwised (6510680256), Thammasat University.

**Project page:** a teaching walkthrough of this repository, in `docs/` and published with GitHub Pages.

Built for the CN466 AIoT mini project, inspired by
[AIoT for Beginners](https://vsupacha.github.io/aiot-for-beginners/).

## The core idea: AI translates, code decides

```mermaid
flowchart LR
    U[Operator on Telegram] -->|"alert me above 30 degrees"| G[Gateway]
    G -->|text| L[Local LLM<br/>Ollama]
    L -->|"JSON command"| G
    G -->|validate against allowlist<br/>ask human to confirm| G
    G -->|MQTT cmd + id| B[Cucumber RIS board]
    B -->|MQTT ack with same id| G
    B -->|telemetry every 5 s| G
    G -->|reply / alarm alerts| U
```

1. The LLM can only answer with JSON that matches a fixed schema (Ollama structured output).
2. The gateway checks every field against an allowlist and numeric ranges. Anything else is rejected.
3. Commands that could hide a real alarm (changing a limit, muting alerts) need a **Yes** tap.
4. Commands for the board carry an `id`. The bot says "Confirmed" only after the board's ack with
   the same `id` arrives, so the operator sees proof the task ran, not just that it was sent.
5. If the LLM is down, a keyword fallback keeps the system usable, and every reply states which
   path (`AI` or `keyword rules`) produced the command.

### What a command looks like end to end

```mermaid
sequenceDiagram
    participant O as Operator (Telegram)
    participant G as Gateway
    participant L as LLM (Ollama)
    participant B as Board
    O->>G: blink the rack LED for 10 seconds
    G->>L: system prompt + message, JSON schema
    L-->>G: {"intent":"locate","seconds":10}
    G->>G: validate (locate, 1..60 s)
    G->>B: cn466/srv/rack-01/cmd {"id":7,"action":"locate","seconds":10}
    B-->>G: cn466/srv/rack-01/ack {"id":7,"ok":true,"detail":"LED blinking for 10 s"}
    G-->>O: AI (qwen3.5:2b, 4.8 s) understood: {...}<br/>Confirmed by rack-01: LED blinking for 10 s
```

## Hardware

| Part | Detail |
|---|---|
| Board | Gravitech **Cucumber RIS** (ESP32-S2), PlatformIO board `esp32-s2-saola-1` |
| I2C bus | SDA = GPIO 41, SCL = GPIO 40 |
| HTS221 | temperature + humidity, I2C 0x5F |
| BMP280 | pressure, I2C 0x76 (chip id 0x58) |
| MPU6050 | accelerometer, I2C 0x68, used for vibration / tamper |
| LED | GPIO 2, **active-low** (lit when the pin is LOW): 5 Hz blink = "locate me", 1 Hz blink = alarm active, off = normal |

The I2C addresses above were read from the real board with the boot-time I2C scan in the firmware.

**Vibration** is reported as the peak deviation of the acceleration magnitude from its at-rest
value, in g, over each report interval (sampled at 100 Hz, +/-4 g range, 44 Hz low-pass filter).
The board measures its at-rest value at boot, so keep it still for the first second.

Why a baseline instead of the textbook 1 g? A still accelerometer should read exactly 1 g of
gravity, but the MPU6050 on our board reads **0.725 g** at rest, every boot (`MPU6050 at rest:` in
the serial log). The library scales correctly for the configured range, so this comes from the
sensor itself. Measuring the *change* from the board's own at-rest value keeps the alarm working
regardless. If the error is a sensitivity (scale) error rather than an offset, `vibration_g` reads
about 27 % low; we have not run the six-orientation test that would tell the two apart. Lesson:
check every sensor against a known physical value before trusting its absolute numbers.

### Debugging story: a slow LED that was really a slow I2C bus

`locate` should blink the LED at 5 Hz. On the real board it gave about 3 slow pulses in 10 s,
even though the board acked the command. How we found the cause:

1. **Measure, don't guess.** Temporary telemetry fields showed that the main loop ran only every
   ~373 ms, and that one MPU6050 read took 189 ms instead of ~3 ms. The LED is updated from the
   loop, so a 100 ms on/off pattern sampled every 373 ms turns into slow, irregular pulses (aliasing).
2. **Per byte or per transaction?** A boot-time benchmark with raw `Wire` calls showed the time
   growing with the number of bytes, ~7.4 ms per byte. So the bus clock was ~1.2 kHz instead of
   100 kHz. That is 80x slow, which equals 80 MHz (APB clock) / 1 MHz (REF_TICK clock).
3. **Read the driver source.** In ESP-IDF 4.4.7 (used by Arduino-ESP32 2.0.17), 10 NACKs in a row
   or a timeout make the driver reset the I2C peripheral. On the ESP32-S2 that reset switches the
   clock source to the 1 MHz REF_TICK but keeps the dividers calculated for 80 MHz. Our boot-time
   scan of all 126 addresses gets ~120 NACKs, so it triggered the bug on every boot.
4. **Prove it on the board.** We printed the clock-source register bit and timed five 14-byte reads:

   | Point in boot | Clock source | 5 x 14-byte read |
   |---|---|---|
   | before the scan | APB 80 MHz | 8.2 ms |
   | after the scan | REF_TICK 1 MHz | 626 ms |
   | after `Wire.end(); Wire.begin()` | APB 80 MHz | 8.2 ms |

The fix is that re-init right after the scan. Afterwards the slowest loop pass was ~20 ms, one
MPU6050 read 3 ms, and `locate` blinks at 5 Hz. It also fixed sensing: vibration had really been
sampled at ~5 Hz, not 100 Hz, so short knocks could be missed. Lesson: a wrong output (the LED) can
come from a shared resource somewhere else (the bus). A command that is acked correctly can still
run wrong, so time it.

## Repository layout

```
firmware/                 PlatformIO project for the Cucumber RIS (Arduino framework)
  src/main.cpp            sensors, MQTT telemetry, command handling, acks, LED patterns
  include/secret.example.h  copy to secret.h (gitignored): Wi-Fi + broker IP
gateway/                  Python service, runs in Docker
  bot.py                  Telegram bot, MQTT client, alarm rules, confirmation flow
  translator.py           LLM call (Ollama), keyword fallback, command validation
  simulate_board.py       fake board with the same MQTT contract, for testing without hardware
  benchmark.py            compares LLMs on accuracy and latency
  tests/                  unit tests (unittest)
mosquitto/mosquitto.conf  MQTT broker config
compose.yml               mosquitto + ollama + gateway
.env.example              copy to .env (gitignored): bot token, allowed chat ids, model
docs/                     project web page for GitHub Pages: index.html, img/ (Telegram screenshots)
```

## Quick start

**You need:** Docker Desktop, PlatformIO (VS Code extension or CLI), a Telegram account, and a
Cucumber RIS on the **same 2.4 GHz Wi-Fi network** as the PC.

1. **Create a Telegram bot.** Message `@BotFather`, send `/newbot`, keep the token.
2. **Configure the gateway.** Copy `.env.example` to `.env` and set `TELEGRAM_TOKEN`.
3. **Start the services and download the model** (about 2.7 GB for `qwen3.5:2b`):
   ```
   docker compose up -d --build
   docker compose exec ollama ollama pull qwen3.5:2b
   ```
4. **Allow your chat.** Send `/start` to your bot. It replies with your chat id. Put it in `.env`
   as `ALLOWED_CHAT_IDS=<id>` and run `docker compose up -d gateway` to apply.
5. **Flash the board.** Copy `firmware/include/secret.example.h` to `secret.h`, fill in Wi-Fi and
   the PC's LAN IP as `MQTT_HOST`, then:
   ```
   cd firmware
   pio run -t upload -t monitor
   ```
   The serial log should show the I2C scan, `HTS221 ok`, `BMP280 ok`, `MPU6050 ok`,
   `Wi-Fi connected` and `MQTT connect... ok`.
6. **Talk to it** in Telegram:
   - `how is the server room?`
   - `alert me if it goes above 30 degrees` (tap **Yes**)
   - `blink the rack LED for 10 seconds`
   - `mute alerts for 15 minutes` / `turn the alerts back on`
   - `/status` shows readings without using the AI

No board yet? Run the simulator instead of step 5 (see [Testing without hardware](#testing-without-hardware)).

## MQTT contract

Base topic: `cn466/srv/<device_id>` (default `rack-01`). The broker is Mosquitto on port 1883.

| Topic | Direction | Payload |
|---|---|---|
| `telemetry` | board -> gateway | `{"temperature_c":25.31,"humidity_pct":55.2,"pressure_hpa":1008.2,"vibration_g":0.012,"interval_s":5,"rssi_dbm":-55}` |
| `cmd` | gateway -> board | `{"id":7,"action":"locate","seconds":10}`, `{"id":8,"action":"set_interval","seconds":10}`, `{"id":9,"action":"alarm","on":true}` |
| `ack` | board -> gateway | `{"id":7,"ok":true,"detail":"LED blinking for 10 s"}` |
| `status` | board -> gateway | retained `online` / `offline` (`offline` is the MQTT last will, sent by the broker when the board drops). The gateway logs and ignores any other payload. |

A sensor that fails to start is left out of `telemetry` instead of stopping the board. The board
re-validates every command, because anything on the network can publish to `cmd`.

## Commands the AI may produce

| Intent | Fields | Range | Runs on | Needs Yes |
|---|---|---|---|---|
| `status` | | | gateway | no |
| `set_threshold` | `metric`, `bound`, `value` | temperature_c 0-50 degC, humidity_pct 0-100 %RH, vibration_g 0.01-4 g (high only) | gateway | **yes** |
| `mute_alarm` | `minutes` | 0-240 (0 = alerts back on) | gateway | **yes** if > 0 |
| `set_interval` | `seconds` | 2-60 | board (acked) | no |
| `locate` | `seconds` | 1-60, default 10 | board (acked) | no |
| `none` | | | gateway (shows help) | no |

Default alarm limits: temperature 18-27 degC, humidity 40-60 %RH, vibration 0.2 g. They are
starting values, editable from chat. An alarm clears only once the value is back inside the limit
by a margin (0.5 degC, 2 %RH), so a reading sitting on the limit does not flood the chat.

Alerts pushed to Telegram: a metric crossing its limit, the alarm clearing, the board going offline,
and the board coming back. Muting stops Telegram alerts only; the LED on the rack still shows the alarm.

## Choosing the model: what the benchmark showed

`gateway/benchmark.py` sends phrases the prompt never shows and compares the validated command with
the expected one. CPU only (Ryzen 5 5600, Docker Desktop), temperature 0.

| Prompt version | qwen2.5:1.5b | qwen3.5:2b |
|---|---|---|
| v1, 18 phrases | 15/18, median 0.71 s | 15/18, median 4.60 s |
| v2, 23 phrases (5 held out) | 18/23, median 0.72 s | **22/23**, median 4.86 s |

Lessons worth taking to a real deployment:

- **The allowlist limits the damage but cannot catch a well-formed wrong command.**
  `qwen2.5:1.5b` turned "disable the temperature warning" into "set the temperature low limit to
  0 degC", which is inside the allowed range and would have passed. This is why limit changes and
  mutes need a human **Yes**.
- **Both models made the same mistakes on v1**, so the prompt was the problem, not the model. v2
  adds three general rules (vibration has only a high limit; include a duration only if stated;
  remove/disable/reset requests are `none`). Five new phrases were added *after* tuning to check
  the rules generalize instead of memorizing the test set.
- **Range checks still matter.** `qwen3.5:2b` once proposed a limit of 999999999 and once a locate
  time of 0 s. Both were rejected by the validator before reaching anything.
- **Speed vs. accuracy is a real trade-off on CPU.** The default is `qwen3.5:2b` (about 5 s per
  message, shown as "typing..." in Telegram). Change `OLLAMA_MODEL` in `.env` to try others.

Run it yourself (models must be pulled first):
```
docker compose exec ollama ollama pull qwen2.5:1.5b
docker compose run --rm --no-deps gateway python benchmark.py qwen2.5:1.5b qwen3.5:2b
```

## Testing without hardware

```
# unit tests: validator, keyword fallback, LLM-down fallback
docker compose run --rm --no-deps gateway python -m unittest discover -s tests

# fake board: same topics, acks and last will as the firmware
docker compose run --rm -T --no-deps --name rack-sim gateway python -u simulate_board.py --host mosquitto --temp 26 --ramp 0.3
```
`--ramp 0.3` raises the temperature 0.3 degC per report, so the alarm fires within about 20 s.
`docker stop rack-sim` cuts it off like a power loss, which triggers the OFFLINE alert.
Do not run the simulator and the real board with the same `device_id` at the same time.

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| Serial log stops at `I2C devices:` after an upload | A reset in the middle of an I2C transfer can leave a sensor holding SDA low (the sensors stay powered through a reset). We hit this on two uploads in a row, while the bus was still 80x slow (see the debugging story above) and busy most of the time. The firmware now clears the bus at every boot (`clearI2cBus()`: clock SCL until SDA is released, then a STOP) and logs `I2C bus at boot: SDA=.. SCL=..`. `SDA=0 SCL=1` means a stuck bus was found and cleared. If it still hangs, unplug USB for 5 s. |
| `locate` gives a few slow pulses instead of a 5 Hz blink | The I2C bus is running 80x slow (see the debugging story above). The firmware re-inits `Wire` after the boot scan. A sensor that stops answering at runtime triggers the same driver reset, so the bus slows down again until the next reboot. |
| `MQTT connect... failed, state=-2` | The board cannot reach the broker. Check that PC and board are on the same network (ping the board's IP from the PC), that `MQTT_HOST` is the PC's current IP, and that Docker is running. |
| Bot replies "This chat is not allowed" | Add the chat id it shows to `ALLOWED_CHAT_IDS` in `.env`, then `docker compose up -d gateway`. |
| Bot says "No confirmation from rack-01" | The board did not ack within 5 s. Check that it is online (`/status`) and on the same `DEVICE_ID`. |
| LED lit when it should be off | Boards with an active-high LED need `LED_ON`/`LED_OFF` swapped in `main.cpp`. |

## Security and limitations

This is a teaching system on a trusted LAN. Before using the pattern on real equipment:

- **MQTT has no login and no TLS** (`allow_anonymous true`). Anyone on the network can read
  telemetry or publish commands. Add Mosquitto users/ACLs and TLS (port 8883) for real use.
- **Telegram access** is limited to `ALLOWED_CHAT_IDS`. Unknown chats are refused and logged.
- **Chat text stays local.** The LLM runs in your own Ollama container; nothing is sent to a cloud AI.
- **State is in memory.** Limits and mute reset to the defaults when the gateway restarts.
- **One board per gateway** (`DEVICE_ID`). The topics already include the device id, so more boards
  is a gateway change, not a firmware change.
- **Alarm logic lives in the gateway.** If the PC is down, the board keeps reporting but nothing
  raises an alarm. Moving a fallback threshold onto the board is a natural next step.
- **Alerts are not retried.** If the PC loses internet while an alarm fires, the Telegram alert
  fails, is logged, and is not sent again. A real system would queue and retry, or add a second channel.
- **IP addresses come from DHCP.** If the PC's IP changes, update `MQTT_HOST` and reflash.

## Project status

- [x] Design: server-room monitor, Telegram UI, local LLM, allowlisted commands with device acks
- [x] Firmware builds; all three sensors detected on the real board; Wi-Fi connects
- [x] Broker, Ollama and gateway run in Docker; bot connects to MQTT and Telegram
- [x] Unit tests pass (host Python 3.13 and container Python 3.14)
- [x] Model benchmark and prompt v2; default model `qwen3.5:2b`
- [x] Confirmation step for limit changes and mutes
- [x] End-to-end with the simulator: alarm, Telegram alert, LED ack, offline/online alerts
- [x] Telegram flows checked by hand: status, limit change with Yes, locate with ack
- [x] End-to-end with the real board over MQTT: telemetry, alarms, alarm LED and locate acks
- [x] Real-board LED: active-low polarity fixed; 5 Hz `locate` blink after the I2C clock fix
- [x] Project web page written (`docs/index.html`)
- [ ] Project web page published with GitHub Pages
- [ ] Demo video: issuing commands and verifying them with AI
