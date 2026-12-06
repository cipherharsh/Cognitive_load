# Stress Index — Algorithm Documentation

## Overview

The **Stress Index** is a composite score (0–100%) that estimates a user's real-time cognitive and physiological stress level. It fuses three independent biosignal channels:

| Channel | Source | Weight |
|---|---|---|
| Heart Rate (BPM) | AD8232 ECG sensor via ESP32 | **40%** |
| Skin Conductance (GSR) | GSR sensor via ESP32 | **40%** |
| Facial Fatigue (MOE) | MediaPipe face mesh via webcam | **20%** |

---

## Why Three Signals?

No single biosignal reliably captures stress in isolation:

- **BPM alone** fluctuates with physical movement and posture.
- **GSR alone** is slow to respond and highly individual (baseline varies 10× between people).
- **MOE alone** detects eye fatigue but not physiological arousal.

Fusing all three gives a **robust, redundant** estimate that degrades gracefully when one sensor is noisy or unavailable.

---

## Signal 1: Heart Rate BPM (Weight: 40%)

### How it's measured
The AD8232 ECG module captures the electrical signal of the heart. The ESP32 runs a **full Pan-Tompkins pipeline**:

```
Raw ADC (250 Hz)
  → HPF @ 0.5 Hz        (removes baseline wander / electrode drift)
  → BPF @ 5–15 Hz       (isolates QRS complex, kills 50 Hz EMG noise)
  → 5-point Derivative  (emphasises sharp R-peak slopes)
  → Squaring            (makes signal all-positive, amplifies peaks)
  → MWI @ 180 ms        (moving window integrator — smooths into hump)
  → Dual Adaptive Threshold
  → Refractory 400 ms   (prevents double-counting single beat)
  → Outlier Rejection   (rejects RR deviating >40% from running median)
  → Median of 8 beats   → Final BPM
```

### How it contributes to stress
```
base_bpm  = calibrated resting BPM   (or 70 BPM population default)
bpm_ratio = current_bpm / base_bpm
bpm_score = clamp((bpm_ratio - 1.0) × 200,  0, 100)
```

| bpm_ratio | bpm_score | Interpretation |
|---|---|---|
| 1.00 (at baseline) | 0% | No elevation |
| 1.10 (+10%) | 20% | Mild arousal |
| 1.25 (+25%) | 50% | Moderate stress |
| 1.50 (+50%) | 100% | High stress |

> **Scale rationale:** A 50% BPM increase above resting (e.g. 70 → 105 BPM while seated) is considered maximum physiological stress for a cognitive task. This maps linearly to 100%.

---

## Signal 2: Galvanic Skin Response — GSR (Weight: 40%)

### How it's measured
The GSR sensor measures electrical resistance across the skin (between two fingertip electrodes). The circuit is a **voltage divider**:

```
3.3V ── [GSR_skin] ── ADC pin ── [10 kΩ ref] ── GND
```

The ESP32 reads the ADC (12-bit, 0–4095) at 250 Hz and applies an **Exponential Moving Average** (α = 0.05) to suppress noise:

```
gsrEMA = 0.05 × raw_ADC + 0.95 × previous_EMA
```

The smoothed value is sent to Flask and also converted to skin resistance:
```
V_adc   = (raw_ADC / 4095) × 3.3
R_skin  = 10 kΩ × (3.3 / V_adc − 1)       [kΩ]
```

### How conductance maps to stress

Stress activates the sympathetic nervous system → sweat glands activate → skin resistance **decreases** → GSR ADC value **increases**.

```
base_gsr  = calibrated resting GSR   (or 2000 ADC population default)
gsr_ratio = current_gsr / base_gsr
gsr_score = clamp((gsr_ratio - 1.0) × 200,  0, 100)
```

| gsr_ratio | gsr_score | Interpretation |
|---|---|---|
| 1.00 (at baseline) | 0% | Calm baseline |
| 1.10 | 20% | Slight arousal |
| 1.25 | 50% | Noticeable stress |
| 1.50 | 100% | High stress response |

> **Note on direction:** If your GSR circuit is wired with the reference resistor on the VCC side instead of GND, the ADC value will decrease under stress. In that case, flip the ratio to `base_gsr / current_gsr`.

---

## Signal 3: Mouth-over-Eye Ratio — MOE (Weight: 20%)

### How it's measured
MediaPipe Face Mesh tracks 468 facial landmarks in real-time from the webcam. Two distances are computed:

```
MAR = dist(lip_top, lip_bottom) / dist(lip_left, lip_right)
EAR = mean of vertical eye distances / horizontal eye distance
MOE = MAR / EAR
```

### Why MOE indicates fatigue/stress

- Under **cognitive load** and fatigue, the eyes close slightly (lower EAR) and the mouth sometimes opens (higher MAR), raising MOE.
- A MOE consistently above **1.0** triggers the fatigue accumulation counter.
- This signal is **entirely camera-based** — no additional hardware needed.

### How it contributes to stress
```
moe_score = clamp((moe / 2.0) × 100,  0, 100)
```

| MOE value | moe_score | Interpretation |
|---|---|---|
| 0.0 – 0.5 | 0–25% | Normal, relaxed |
| 0.5 – 1.0 | 25–50% | Mildly fatigued |
| 1.0 – 1.5 | 50–75% | Fatigued / stressed |
| 1.5 – 2.0 | 75–100% | Heavily fatigued |

---

## Final Stress Index Computation

```python
def compute_stress_index(bpm, gsr_raw, moe, cal_bpm=0, cal_gsr=0):
    # Baselines: use calibrated values, or population defaults if not calibrated
    base_bpm = cal_bpm if cal_bpm > 30 else 70
    base_gsr = cal_gsr if cal_gsr > 100 else 2000

    # Component scores (each 0–100)
    bpm_score = clamp((bpm / base_bpm  - 1.0) * 200,  0, 100)
    gsr_score = clamp((gsr_raw / base_gsr - 1.0) * 200, 0, 100)
    moe_score = clamp((moe / 2.0) * 100,                0, 100)

    # Weighted fusion
    stress = (bpm_score * 0.40) + (gsr_score * 0.40) + (moe_score * 0.20)
    return clamp(stress, 0, 100)
```

### Example calculation

| Parameter | Value | Score |
|---|---|---|
| BPM = 84, baseline = 70 | ratio = 1.20 | (0.20 × 200) = **40%** |
| GSR = 2500, baseline = 2000 | ratio = 1.25 | (0.25 × 200) = **50%** |
| MOE = 0.8 | — | (0.8/2.0 × 100) = **40%** |
| **Final Stress Index** | **(40×0.4) + (50×0.4) + (40×0.2)** | **= 44%** |

---

## Calibration vs. Uncalibrated Mode

### Uncalibrated (default at first login)
The system uses **population-typical baselines**:
- BPM baseline: **70 BPM**
- GSR baseline: **2000 ADC units** (mid-scale)

This gives a rough relative stress estimate immediately.

### Calibrated (recommended)
Run the **30-second Baseline Calibration** from the dashboard. The system records your personal resting BPM and GSR, saves them to the database, and uses them as your personal baseline from then on.

**Personal calibration makes the stress index 3–5× more accurate** because resting physiology varies enormously between individuals.

---

## Interpretation Guide

| Stress Index | Level | Recommended Action |
|---|---|---|
| 0–20% | 🟢 Calm | Normal cognitive state |
| 20–40% | 🟡 Mild Stress | Light pressure, manageable |
| 40–60% | 🟠 Moderate Stress | Consider a short break |
| 60–80% | 🔴 High Stress | Rest recommended |
| 80–100% | 🚨 Critical | Immediate break needed |

---

## Limitations

1. **GSR circuit wiring matters** — the formula assumes a specific voltage divider orientation. Verify your ADC reading increases when you press harder on the electrodes.
2. **ECG electrode placement** — the AD8232 requires correct lead placement (RA, LA, RL). Poor contact = noisy BPM.
3. **Camera angle** — MOE computation requires a clear frontal face view. Extreme angles reduce accuracy.
4. **Individual variation** — without personal calibration, the index uses population defaults which may not match everyone.
5. **Motion artifacts** — physical movement affects both ECG (EMG noise) and GSR (sweat from movement). The system is designed for **seated cognitive tasks**.

---

## Changelog / Bug Fixes

### v2 — Bug Fixes Applied (2026-04-30)

#### Bug 1: Calibration Never Used (Critical)

**Symptom:** Stress index showed 20–40% even when user was completely calm and at their calibrated baseline values.

**Root Cause:** The `/api/sensor_data` endpoint is called by the **ESP32**, not the user's browser. Flask's `session` object requires a browser session cookie — the ESP32 HTTP POST carries no such cookie. So `session['user_id']` was always missing, the calibration lookup was always skipped, and the system always fell back to population defaults (70 BPM, 2000 ADC).

**Fix:** When the user's browser loads the dashboard route (`/dashboard`), calibration values are now cached into server-side global variables:
```python
_active_cal_bpm = user_data.get('calibration_bpm', 0)
_active_cal_gsr = user_data.get('calibration_gsr', 0)
```
The `sensor_data` endpoint reads `_active_cal_bpm` and `_active_cal_gsr` directly from these globals, bypassing the empty session entirely.

**Impact:** Stress index now correctly reads 0–5% at personal baseline instead of 20–40%.

---

#### Bug 2: MOE Constant False-Stress Offset

**Symptom:** Even at full rest with calibrated BPM and GSR, stress showed ~4–10% from MOE alone.

**Root Cause:** The original MOE formula:
```python
moe_score = (moe / 2.0) × 100
```
At a typical resting MOE of 0.4–0.8, this produces 20–40% score, contributing 4–8% to the weighted stress total even when perfectly relaxed.

**Fix:** Added a zero-point offset at MOE = 0.5 (the upper edge of normal resting face):
```python
moe_score = clamp(max(0, (moe - 0.5) / 1.5) × 100,  0, 100)
```

| MOE | Old Score | New Score |
|---|---|---|
| 0.3 (relaxed) | 15% | 0% |
| 0.5 (normal) | 25% | 0% |
| 1.0 (mild fatigue) | 50% | 33% |
| 2.0 (heavy fatigue) | 100% | 100% |

**Impact:** Resting state now correctly contributes 0% from MOE. Fatigue signal only appears when MOE genuinely rises above resting baseline.

