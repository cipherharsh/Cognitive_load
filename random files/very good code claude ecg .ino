/*
  ================================================
  ECG Monitor — AD8232 + ESP32 DevKit v1
  v4 — Auto-calibrating threshold
  ================================================
  WIRING:
    AD8232 GND    → ESP32 GND
    AD8232 3.3V   → ESP32 3.3V
    AD8232 OUTPUT → GPIO 34  (analog input)
    AD8232 LO-    → GPIO 33  (digital input)
    AD8232 LO+    → GPIO 32  (digital input)
  ================================================
*/

// ── Pin Definitions ──────────────────────────
#define ECG_PIN      34
#define LO_MINUS     33
#define LO_PLUS      32

// ── Auto-Threshold Settings ───────────────────
// Calibration runs for first CALIB_MS milliseconds
// Threshold = peak found during calib × CALIB_RATIO
#define CALIB_MS        5000    // 5 seconds calibration on startup
#define CALIB_RATIO     0.85f   // Threshold = 85% of observed peak

// ── BPM Detection ────────────────────────────
#define PEAK_HYSTERESIS   350
#define REFRACTORY_MS     350
#define BPM_AVG_SIZE        8

// ── Lead-Off Debounce ─────────────────────────
#define LEADOFF_DEBOUNCE_MS  80

// ── Sampling ──────────────────────────────────
#define SAMPLE_RATE_HZ    250
#define CIRC_BUF_SIZE     512

// ── Globals ───────────────────────────────────
hw_timer_t*  sampleTimer = NULL;
portMUX_TYPE timerMux    = portMUX_INITIALIZER_UNLOCKED;

volatile uint16_t sampleBuf[CIRC_BUF_SIZE];
volatile uint32_t sampleHead = 0;
uint32_t          sampleTail = 0;

// Threshold (auto-set after calibration)
uint16_t PEAK_THRESHOLD = 2650;   // fallback default
bool     calibDone      = false;
uint16_t calibMax       = 0;
uint16_t calibMin       = 4095;

// BPM
unsigned long bpmBuffer[BPM_AVG_SIZE] = {0};
uint8_t       bpmIdx     = 0;
unsigned long lastPeakMs = 0;
bool          abovePeak  = false;
float         bpm        = 0.0;

// Window peak tracking for re-calibration
uint16_t windowMax = 0;
uint16_t windowMin = 4095;

// Lead-off debounce
bool          leadOff         = false;
bool          loRaw           = false;
unsigned long loDebounceStart = 0;

unsigned long lastPrint      = 0;
unsigned long lastDiagnostic = 0;
unsigned long startMs        = 0;

// ─────────────────────────────────────────────
// ISR — ADC only
// ─────────────────────────────────────────────
void IRAM_ATTR onTimer() {
  portENTER_CRITICAL_ISR(&timerMux);
  uint16_t raw = (uint16_t)analogRead(ECG_PIN);
  uint32_t next = (sampleHead + 1) % CIRC_BUF_SIZE;
  if (next != sampleTail) {
    sampleBuf[sampleHead] = raw;
    sampleHead = next;
  }
  portEXIT_CRITICAL_ISR(&timerMux);
}

// ─────────────────────────────────────────────
// Lead-Off with debounce
// ─────────────────────────────────────────────
void updateLeadOff() {
  bool reading = digitalRead(LO_PLUS) || digitalRead(LO_MINUS);
  if (reading != loRaw) {
    loRaw = reading;
    loDebounceStart = millis();
  }
  if ((millis() - loDebounceStart) >= LEADOFF_DEBOUNCE_MS) {
    if (loRaw != leadOff) {
      leadOff = loRaw;
      if (leadOff) {
        Serial.println(">> LEAD OFF — check electrode contact");
        bpm = 0; bpmIdx = 0; lastPeakMs = 0; abovePeak = false;
        memset((void*)bpmBuffer, 0, sizeof(bpmBuffer));
      } else {
        Serial.println(">> LEAD ON — re-calibrating threshold...");
        // Restart calibration when leads reconnect
        calibDone = false;
        calibMax  = 0;
        calibMin  = 4095;
        startMs   = millis();
      }
    }
  }
}

// ─────────────────────────────────────────────
// Auto-Calibration
// Runs for CALIB_MS after boot or lead reconnect
// ─────────────────────────────────────────────
void runCalibration(uint16_t sample) {
  if (calibDone) return;

  if (sample > calibMax) calibMax = sample;
  if (sample < calibMin) calibMin = sample;

  if (millis() - startMs >= CALIB_MS) {
    calibDone = true;

    if (calibMax > 1500) {
      // Good signal — set threshold at 85% of observed peak
      PEAK_THRESHOLD = (uint16_t)(calibMax * CALIB_RATIO);
      Serial.println("============================");
      Serial.println(" AUTO-CALIBRATION COMPLETE");
      Serial.printf("  Observed peak  : %d\n", calibMax);
      Serial.printf("  Observed trough: %d\n", calibMin);
      Serial.printf("  Set threshold  : %d\n", PEAK_THRESHOLD);
      Serial.println("============================");
    } else {
      Serial.println("============================");
      Serial.println(" CALIBRATION WARNING");
      Serial.println("  Signal too weak — check pads");
      Serial.printf("  Best peak seen : %d (need > 1500)\n", calibMax);
      Serial.printf("  Keeping default: %d\n", PEAK_THRESHOLD);
      Serial.println("============================");
    }
  }
}

// ─────────────────────────────────────────────
// BPM Detection
// ─────────────────────────────────────────────
void detectBPM(uint16_t sample) {
  if (leadOff || !calibDone) { abovePeak = false; return; }

  if (sample > windowMax) windowMax = sample;
  if (sample < windowMin) windowMin = sample;

  unsigned long now = millis();

  if (!abovePeak && sample >= PEAK_THRESHOLD) {
    abovePeak = true;
    if (lastPeakMs > 0) {
      unsigned long interval = now - lastPeakMs;
      if (interval >= REFRACTORY_MS && interval < 2000) {
        bpmBuffer[bpmIdx % BPM_AVG_SIZE] = interval;
        bpmIdx++;
        uint8_t count = min((uint8_t)bpmIdx, (uint8_t)BPM_AVG_SIZE);
        unsigned long sum = 0;
        for (uint8_t i = 0; i < count; i++) sum += bpmBuffer[i];
        bpm = (sum > 0) ? (60000.0f * count / (float)sum) : 0.0f;
      }
    }
    lastPeakMs = now;
  } else if (abovePeak && sample < (PEAK_THRESHOLD - PEAK_HYSTERESIS)) {
    abovePeak = false;
  }
}

// ─────────────────────────────────────────────
// SETUP
// ─────────────────────────────────────────────
void setup() {
  Serial.begin(115200);
  delay(500);

  Serial.println("============================");
  Serial.println(" ECG Monitor v4 — AD8232");
  Serial.println("============================");
  Serial.printf(" Calibrating for %d seconds...\n", CALIB_MS / 1000);
  Serial.println(" Place electrodes and stay still!");
  Serial.println("============================");

  pinMode(LO_PLUS,  INPUT_PULLDOWN);
  pinMode(LO_MINUS, INPUT_PULLDOWN);

  analogReadResolution(12);
  analogSetAttenuation(ADC_11db);

  sampleTimer = timerBegin(0, 80, true);
  timerAttachInterrupt(sampleTimer, &onTimer, true);
  timerAlarmWrite(sampleTimer, 1000000 / SAMPLE_RATE_HZ, true);
  timerAlarmEnable(sampleTimer);

  startMs = millis();

  Serial.println("ECG:BPM");
}

// ─────────────────────────────────────────────
// LOOP
// ─────────────────────────────────────────────
void loop() {
  unsigned long now = millis();

  updateLeadOff();

  // Drain sample buffer
  while (sampleTail != sampleHead) {
    uint16_t s = sampleBuf[sampleTail];
    sampleTail = (sampleTail + 1) % CIRC_BUF_SIZE;
    runCalibration(s);
    detectBPM(s);
  }

  // Serial Plotter @ 100 Hz
  if (now - lastPrint >= 10) {
    lastPrint = now;
    uint32_t head = sampleHead;
    uint16_t latest = sampleBuf[(head == 0 ? CIRC_BUF_SIZE : head) - 1];

    if (leadOff) {
      Serial.println("2048,0");
    } else if (!calibDone) {
      // Show raw signal during calibration, BPM = 0
      Serial.print(latest);
      Serial.println(",0");
    } else {
      Serial.print(latest);
      Serial.print(",");
      Serial.println((int)bpm);
    }
  }

  // Diagnostic every 5 seconds
  if (now - lastDiagnostic >= 5000) {
    lastDiagnostic = now;
    uint32_t head = sampleHead;
    uint16_t latest = sampleBuf[(head == 0 ? CIRC_BUF_SIZE : head) - 1];

    Serial.println("----------------------------");
    if (!calibDone) {
      unsigned long remaining = (CALIB_MS - (now - startMs)) / 1000;
      Serial.printf("  CALIBRATING... %lus left\n", remaining);
      Serial.printf("  Peak seen so far: %d\n", calibMax);
    } else {
      Serial.print("  Lead     : "); Serial.println(leadOff ? "OFF" : "ON");
      Serial.printf("  Raw ADC  : %d\n", latest);
      Serial.printf("  Threshold: %d\n", PEAK_THRESHOLD);
      Serial.printf("  Win peak : %d  Win trough: %d\n", windowMax, windowMin);
      Serial.print("  BPM      : ");
      if (bpm > 0) {
        Serial.println((int)bpm);
      } else {
        Serial.println("0 — threshold may need adjustment");
        // Auto-adjust hint
        if (windowMax > 0 && windowMax < PEAK_THRESHOLD) {
          uint16_t suggested = (uint16_t)(windowMax * CALIB_RATIO);
          Serial.printf("  >> Peaks only reaching %d\n", windowMax);
          Serial.printf("  >> Try: PEAK_THRESHOLD = %d\n", suggested);
        }
      }
      windowMax = 0;
      windowMin = 4095;
    }
    Serial.println("----------------------------");
  }
}
