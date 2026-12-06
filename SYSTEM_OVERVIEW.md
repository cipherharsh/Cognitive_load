# Cognitive Load Monitor — System Overview

## What This System Does

The Cognitive Load Monitor measures real-time **mental fatigue and stress** of a person while they work, study, or perform any seated cognitive task. It combines a wearable ECG+GSR sensor (connected to an ESP32) with a webcam-based facial analysis system (running on a laptop). All data streams into a live web dashboard.

---

## System Architecture at a Glance

```
[Person]
   │
   ├── [Chest/Wrist ECG Electrodes] → [AD8232 ECG Module] ─┐
   └── [Finger GSR Electrodes] ──────────────────────────── ┤
                                                             │
                                                   [ESP32 DevKit]
                                                   (processes locally
                                                    @ 250 Hz)
                                                             │ WiFi JSON POST @ 10 Hz
                                                             ▼
   [Laptop Webcam] → [Flask + MediaPipe] ──────────── [Flask Server]
                                                             │
                                                             ▼
                                                    [Web Dashboard]
                                                    (browser, any device
                                                     on same WiFi)
```

---

## Hardware

### 1. ESP32 DevKit V1
- **Role:** The brain of the wearable sensor unit
- **Core 1:** Runs the 250 Hz sensor sampling loop (ECG + GSR) — strict timing using `micros()`
- **Core 0:** Runs the WiFi task — sends JSON to Flask every 100ms (10 Hz)
- **Why dual-core:** Separating DSP from WiFi prevents WiFi latency from disrupting sample timing

### 2. AD8232 ECG Module
- A single-lead heart monitor chip with built-in instrumentation amplifier
- Amplifies the tiny ECG electrical signal (~1mV) to the ESP32's ADC range (0–3.3V)
- Has two Lead-Off detection pins (LO+ and LO-) that go HIGH when an electrode loses contact
- **Wiring:**
  ```
  AD8232 OUTPUT → GPIO 34   (ECG analog signal)
  AD8232 LO+    → GPIO 32   (lead-off detect)
  AD8232 LO-    → GPIO 33   (lead-off detect)
  AD8232 3.3V   → ESP32 3.3V
  AD8232 GND    → ESP32 GND
  ```

### 3. GSR Sensor
- Measures **Galvanic Skin Response** (skin electrical conductance)
- Two finger electrodes form a voltage divider with a 10kΩ reference resistor
- Stressed → sweat glands activate → lower resistance → higher ADC reading
- **Wiring:**
  ```
  GSR signal → GPIO 35  (analog input, ADC1_CH7)
  GSR GND    → ESP32 GND
  GSR VCC    → ESP32 3.3V
  ```

### 4. Laptop Webcam
- Captures video at 640×480, processed at 20 FPS
- MediaPipe Face Mesh tracks 468 landmarks for eye and mouth geometry

---

## ESP32 Firmware Logic (`cognitive_esp32_final.ino`)

### Sampling
- Uses `micros()` comparison in the main loop to gate sampling at exactly 250 Hz
- **No hardware timer ISR** — `analogRead()` is not ISR-safe on ESP32 (causes crash)

### ECG Processing — Pan-Tompkins Pipeline

Each raw ECG sample goes through 5 DSP stages before any beat decision is made:

```
Raw ADC (12-bit, 0–4095)
  ↓ Stage 1: HPF @ 0.5 Hz      (Butterworth 2nd-order)
             Removes slow baseline drift from breathing/movement
  ↓ Stage 2: BPF @ 5–15 Hz     (Two-stage Butterworth)
             Isolates the QRS complex, removes EMG muscle noise
  ↓ Stage 3: 5-point Derivative
             Emphasises the steep slopes of the R-peak
             Kills slow T-waves and P-waves
  ↓ Stage 4: Squaring
             Makes all values positive; amplifies large peaks more
  ↓ Stage 5: Moving Window Integration (180ms = 45 samples)
             Averages out noise into a smooth broad hump
             This is the signal that thresholding is applied to
```

### Beat Detection (Dual Adaptive Threshold)
- `sigPeak` tracks the largest MWI values (true QRS humps) — rises fast, decays slowly
- `noisePeak` tracks smaller values (noise floor) — only updated when clearly below QRS zone
- `threshold = noisePeak + 0.25 × (sigPeak − noisePeak)` — adapts to changing signal strength
- A beat is confirmed when MWI rises above threshold then falls back below it (candidate tracking)
- **Refractory period:** 400ms — no second beat within 400ms of the last (prevents double-counting)

### BPM Calculation
- On each confirmed beat: `RR = current_time − last_beat_time`, `instBPM = 60000 / RR`
- RR validation: must be 300–1500ms (40–200 BPM physiological range)
- Outlier rejection: if new BPM deviates >40% from running median, skip it
- Median of last 8 valid RR intervals → final `avg_bpm` (robust to outliers)

### GSR Processing
- Exponential Moving Average: `EMA = 0.05 × raw + 0.95 × prev_EMA`
- α = 0.05 gives ~20-sample lag — smooth signal without losing real stress responses

### Lead-Off Detection
- 80ms debounce on LO+ / LO- pins to prevent false disconnection events
- On lead-off: all BPM state is reset (RR buffer, adaptive thresholds, filters)
- On lead-on: full state reset + DSP filters cleared (prevents transient artifact)

### WiFi Transmission (Core 0)
```json
{"ecg": 2156, "inst_bpm": 72, "avg_bpm": 71, "gsr": 2340, "leads_off": 0}
```
Sent every 100ms to `http://<laptop-ip>:5000/api/sensor_data`

---

## Flask Server Logic (`app.py`)

### Auto-Session Management
- Monitors the `leads_off` field in each ESP32 POST
- **Lead Off → On transition:** Automatically creates a new DB session and starts recording
- **Lead On → Off transition:** Automatically closes the session with status `COMPLETED`
- Manual Start/Stop buttons on the dashboard always override auto-session behavior
- If user manually stops, `_manual_session_stop=True` prevents auto-restart on that connection

### Calibration Cache (Critical Bug Fix)
- The ESP32's HTTP POST has no browser session cookie — Flask's `session` object is always empty in the `/api/sensor_data` route
- **Solution:** When the user's browser loads the dashboard, calibration values are saved to server-side global variables (`_active_cal_bpm`, `_active_cal_gsr`)
- The `sensor_data` endpoint reads from these globals instead of from the session

### Camera Processing (MediaPipe)
- Runs at 20 FPS (frame-rate limited)
- MediaPipe Face Mesh runs on every other frame (10 effective FPS) to reduce CPU load
- Camera locked to 640×480, buffer size 1 (always reads latest frame, no queue lag)
- JPEG encoded at quality 60 (40% smaller, 3× faster encode vs default 95)

### Stress Index Computation
See `STRESS_INDEX_DOCUMENTATION.md` for full detail. Summary:
- BPM 40% + GSR 40% + MOE 20% (weighted fusion)
- Each signal normalized against personal calibration baseline
- Works even without calibration (uses population defaults: 70 BPM, 2000 ADC)
- MOE zero point at 0.5 (typical resting face — prevents false stress at rest)

### Database (SQLite — `cognitive_load.db`)
| Table | Contents |
|---|---|
| `users` | Login credentials + calibration baselines (BPM, GSR, blinks) |
| `sessions` | Each recording session (user, timestamp, status) |
| `telemetry_data` | Per-second snapshots (EAR, MOE, GSR, ECG, BPM, stress) |

---

## Web Dashboard (`templates/index.html`)

### Tabs
| Tab | Content |
|---|---|
| **Dashboard** | Live video feed, ECG waveform, GSR chart, MOE chart, fatigue chart, metric cards |
| **Live Analytics** | Larger metric cards + ECG waveform for presenter/demo view |
| **History** | Session list with per-session MOE and GSR historical graphs |
| **Profile** | Calibration baselines, recalibrate button, logout |

### Live ECG Waveform
- Canvas rendered in JavaScript at 10 Hz
- Polls `/api/ecg_waveform` which returns the last 50 raw ADC values
- Rendered green-on-black oscilloscope style with adaptive Y-axis normalization

### Calibration Flow
1. User clicks "Run 30s Baseline Calibration"
2. Dashboard polls `/api/metrics` every second for 30 seconds
3. Averages collected BPM and GSR values
4. POSTs to `/api/calibrate` → saved to `users` table
5. Page reloads — personal baselines now active

---

## Data Flow Summary

```
ESP32 → POST /api/sensor_data (10 Hz)
  ├── Updates system_metrics dict (ECG, BPM, GSR, leads_off)
  ├── Appends to ECG waveform buffer
  ├── Checks lead transition → auto-start/stop session
  └── Computes stress_index using global calibration cache

Browser → GET /api/metrics (1 Hz)
  └── Reads system_metrics → updates all UI cards + charts

Browser → GET /api/ecg_waveform (10 Hz)
  └── Returns ECG buffer → renders oscilloscope canvas

Camera → generate_frames() [streaming, 20 FPS]
  └── MediaPipe → EAR, MAR, MOE, blink_count → system_metrics

Background thread (1 Hz)
  └── If recording: writes telemetry row to SQLite
      Increments fatigue_time if MOE > 1.0
```

---

## How to Run

```bash
# 1. Install dependencies
pip install flask mediapipe opencv-python werkzeug

# 2. Initialize database (run once)
python update_db.py

# 3. Start server
python app.py

# 4. Flash ESP32
# Open cognitive_esp32_final.ino in Arduino IDE
# Set WIFI_SSID, WIFI_PASS, SERVER_URL (your laptop's IP + :5000)
# Upload to ESP32

# 5. Open dashboard
# Navigate to http://localhost:5000 in your browser
# Use same WiFi network for ESP32 and laptop
```

> **Get your laptop IP:** Run `ipconfig` on Windows → look for "IPv4 Address" under your WiFi adapter.
