/*
  ================================================================
  Cognitive Load Monitor — ESP32 + AD8232 ECG + GSR
  v7 PRECISION — Full Pan-Tompkins Pipeline, No ISR
  ================================================================

  BPM ALGORITHM (why it was reading 200+):
    The previous version used a raw ADC threshold crossing.
    Any EMG noise spike above threshold = fake beat detection.
    
    This version implements a proper Pan-Tompkins pipeline:
      1. HPF (0.5 Hz)  → removes baseline wander & DC offset
      2. BPF (5–15 Hz) → isolates QRS complex, kills EMG noise
      3. Derivative     → emphasizes steep QRS slopes
      4. Squaring       → all-positive, amplifies large peaks
      5. MWI (180ms)   → smooths, makes QRS a broad hump
      6. Dual adaptive threshold (signal_peak + noise_peak)
      7. Refractory 400ms + RR validation (300–1500ms)
      8. Median of 8 valid RR intervals for final BPM

  WIRING:
    AD8232 OUTPUT → GPIO 34  (ECG analog)
    AD8232 LO-    → GPIO 33
    AD8232 LO+    → GPIO 32
    GSR Sensor    → GPIO 35  (analog)
  ================================================================
*/

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>

// ── Network ──────────────────────────────────────────────────────
const char* WIFI_SSID  = "Redmi 13C 5G";
const char* WIFI_PASS  = "123456789";
const char* SERVER_URL = "http://10.108.129.118:5000/api/sensor_data";
const char* API_KEY    = ""; // Optional: match DEVICE_API_KEY env var in Render/Railway

// ── Pins ─────────────────────────────────────────────────────────
#define ECG_PIN      34
#define LO_PLUS      32
#define LO_MINUS     33
#define GSR_PIN      35

// ── Timing ───────────────────────────────────────────────────────
#define SAMPLE_RATE_HZ     250
#define SAMPLE_INTERVAL_US (1000000UL / SAMPLE_RATE_HZ)   // 4000 µs
#define WIFI_INTERVAL_MS   150

// ── Pan-Tompkins Parameters ───────────────────────────────────────
// MWI window: 180ms × 250Hz = 45 samples (standard PT window)
#define MWI_LEN            45
// Derivative kernel length (5-point)
#define DERIV_LEN          5
static const int8_t DERIV_COEFF[DERIV_LEN] = {-1, -2, 0, 2, 1};

// ── Beat Detection ────────────────────────────────────────────────
// No RR < 300ms allowed → max ~200 BPM (physiological ceiling)
// No RR > 1500ms allowed → min 40 BPM (rest)
#define REFRACTORY_MS     400
#define MIN_RR_MS         300
#define MAX_RR_MS         1500
#define RR_BUF_SIZE       8

// ── Lead-Off ─────────────────────────────────────────────────────
#define LEADOFF_DEBOUNCE_MS 80

// ── GSR ──────────────────────────────────────────────────────────
#define GSR_EMA_ALPHA 0.05f

// ================================================================
// SHARED STATE — Core 1 writes, Core 0 WiFi task reads
// ================================================================
volatile int  shared_ecg       = 2048;
volatile int  shared_inst_bpm  = 0;
volatile int  shared_avg_bpm   = 0;
volatile int  shared_gsr       = 2048;
volatile bool shared_leads_off = true;

// 125 Hz ECG waveform batch buffer (Core 1 pushes, Core 0 drains every 100ms)
#define ECG_BATCH_MAX 64
static portMUX_TYPE ecgMux       = portMUX_INITIALIZER_UNLOCKED;
static int16_t      ecgBatch[ECG_BATCH_MAX];
static uint8_t      ecgBatchCount = 0;

// ================================================================
// BIQUAD FILTER (Direct Form II Transposed)
// ================================================================
struct Biquad {
    float b0, b1, b2, a1, a2, w1, w2;
    Biquad(float b0, float b1, float b2, float a1, float a2)
        : b0(b0), b1(b1), b2(b2), a1(a1), a2(a2), w1(0), w2(0) {}
    float process(float x) {
        float y = b0 * x + w1;
        w1 = b1 * x - a1 * y + w2;
        w2 = b2 * x - a2 * y;
        return y;
    }
    void reset() { w1 = 0; w2 = 0; }
};

// Butterworth 2nd-order HPF @ 0.5 Hz, Fs=250 Hz — kills baseline wander
static Biquad hpf(0.99556f, -1.99112f, 0.99556f, -1.99112f, 0.99112f);

// Two-stage Butterworth BPF ≈ 5–15 Hz — isolates QRS, kills EMG noise
static Biquad bq1(0.13072f, 0.0f, -0.13072f, -1.6278f, 0.7386f);
static Biquad bq2(0.13072f, 0.0f, -0.13072f, -1.8424f, 0.9025f);

// Display ECG signal-conditioning pipeline (Fs = 250 Hz):
//   1. 0.67 Hz Butterworth HPF -> eliminates baseline wander & diagonal drift
//   2. 5-sample moving average -> exact notch at 50 Hz & 100 Hz AC mains hum
//   3. 35 Hz Butterworth LPF   -> removes high-frequency EMG/ADC jitter
static Biquad  dispHpf(0.988164f, -1.976327f, 0.988164f, -1.976187f, 0.976467f);
static Biquad  dispLpf(0.117351f,  0.234702f, 0.117351f, -0.825232f, 0.294637f);
static float   dispMaBuf[5] = {};
static uint8_t dispMaIdx    = 0;
static float   dispMaSum    = 0.0f;

// ================================================================
// PAN-TOMPKINS DSP STATE
// ================================================================
// Derivative circular buffer
static float  derivBuf[DERIV_LEN] = {};
static uint8_t derivIdx = 0;

// Moving Window Integrator circular buffer
static float  mwiBuf[MWI_LEN] = {};
static uint8_t mwiIdx = 0;
static float  mwiSum  = 0.0f;

// Adaptive thresholds (dual-threshold Pan-Tompkins)
static float sigPeak  = 50.0f;   // Estimate of true QRS peak in MWI output
static float noisePeak = 10.0f;  // Estimate of noise peak in MWI output
static float threshold = 25.0f;  // Decision threshold between sig/noise

// Beat tracking
static bool     inCandidate = false;
static float    candPeak    = 0.0f;
static uint32_t lastBeatMs  = 0;

// RR buffer for median BPM
static uint32_t rrBuf[RR_BUF_SIZE] = {};
static uint8_t  rrIdx   = 0;
static uint8_t  rrCount = 0;
static float    instBPM = 0.0f;
static float    avgBPM  = 0.0f;

// Lead-off state
static bool          leadOff         = true;
static bool          loRaw           = true;
static unsigned long loDebounceStart = 0;

// GSR EMA
static float gsrEMA = 2048.0f;

// ================================================================
// DERIVATIVE (5-point central difference, Pan-Tompkins)
// ================================================================
static float computeDerivative(float x) {
    derivBuf[derivIdx] = x;
    derivIdx = (derivIdx + 1) % DERIV_LEN;
    float out = 0.0f;
    for (uint8_t i = 0; i < DERIV_LEN; i++) {
        int8_t idx = (int8_t)derivIdx - (int8_t)DERIV_LEN + (int8_t)i;
        if (idx < 0) idx += DERIV_LEN;
        out += DERIV_COEFF[i] * derivBuf[idx];
    }
    return out * 0.125f;   // 1/8 normalisation
}

// ================================================================
// MOVING WINDOW INTEGRATOR
// ================================================================
static float updateMWI(float x) {
    mwiSum -= mwiBuf[mwiIdx];
    mwiBuf[mwiIdx] = x;
    mwiSum += x;
    mwiIdx = (mwiIdx + 1) % MWI_LEN;
    return mwiSum / (float)MWI_LEN;
}

// ================================================================
// MEDIAN BPM (insertion sort, 8 elements max)
// ================================================================
static float computeMedianBPM() {
    if (rrCount == 0) return 0.0f;
    uint32_t sorted[RR_BUF_SIZE];
    uint8_t n = (rrCount < RR_BUF_SIZE) ? rrCount : RR_BUF_SIZE;
    memcpy(sorted, rrBuf, n * sizeof(uint32_t));
    for (uint8_t i = 1; i < n; i++) {
        uint32_t key = sorted[i];
        int8_t j = i - 1;
        while (j >= 0 && sorted[j] > key) { sorted[j+1] = sorted[j]; j--; }
        sorted[j+1] = key;
    }
    uint32_t med = (n % 2 == 0) ? (sorted[n/2-1] + sorted[n/2]) / 2 : sorted[n/2];
    return (med > 0) ? 60000.0f / (float)med : 0.0f;
}

// ================================================================
// RESET ALL ECG STATE (called on lead-off or recalibration)
// ================================================================
static void resetECGState() {
    // Reset filters
    hpf.reset(); bq1.reset(); bq2.reset();
    dispHpf.reset(); dispLpf.reset();
    memset(dispMaBuf, 0, sizeof(dispMaBuf));
    dispMaIdx = 0; dispMaSum = 0.0f;

    // Reset DSP buffers
    memset(derivBuf, 0, sizeof(derivBuf)); derivIdx = 0;
    memset(mwiBuf,   0, sizeof(mwiBuf));   mwiIdx = 0; mwiSum = 0;

    // Reset adaptive thresholds
    sigPeak = 50.0f; noisePeak = 10.0f; threshold = 25.0f;
    inCandidate = false; candPeak = 0;

    // Reset BPM
    instBPM = 0; avgBPM = 0;
    rrCount = 0; rrIdx = 0; lastBeatMs = 0;
    memset(rrBuf, 0, sizeof(rrBuf));

    shared_inst_bpm = 0;
    shared_avg_bpm  = 0;
}

// ================================================================
// LEAD-OFF DEBOUNCE
// ================================================================
void updateLeadOff() {
    bool reading = (digitalRead(LO_PLUS) == HIGH || digitalRead(LO_MINUS) == HIGH);
    if (reading != loRaw) {
        loRaw = reading;
        loDebounceStart = millis();
    }
    if ((millis() - loDebounceStart) >= LEADOFF_DEBOUNCE_MS && loRaw != leadOff) {
        leadOff = loRaw;
        shared_leads_off = leadOff;
        if (leadOff) {
            Serial.println(">> LEAD OFF");
            resetECGState();
        } else {
            Serial.println(">> LEAD ON");
            resetECGState();
        }
    }
}

// ================================================================
// PAN-TOMPKINS PIPELINE + BEAT DETECTION
//
//  Stage 1: HPF removes DC + baseline wander
//  Stage 2: BPF (bq1 → bq2) isolates 5-15 Hz (QRS band)
//  Stage 3: Derivative emphasises sharp slopes
//  Stage 4: Square makes all positive + amplifies large peaks
//  Stage 5: MWI (180ms window) creates smooth broad hump
//  Stage 6: Dual adaptive threshold decides signal vs noise
//  Stage 7: Candidate peak tracking (rise + fall through thresh)
//  Stage 8: RR validation + median BPM update
// ================================================================
float processSample(uint16_t rawADC) {
    if (leadOff) return 0.0f;

    // Stage 1+2: HPF then two-stage BPF
    float x  = hpf.process((float)rawADC - 2048.0f);
    float bp = bq2.process(bq1.process(x)) * 6.0f;  // moderate gain

    // Stage 3+4: derivative then squaring
    float d  = computeDerivative(bp);
    float sq = d * d;

    // Stage 5: Moving Window Integration
    float mwi = updateMWI(sq);

    // ── Adaptive threshold update ──────────────────────────────
    // Signal peak tracks the largest MWI values (likely QRS)
    // Noise peak tracks smaller values (likely noise floor)
    // Both decay slowly so the system adapts to changing signals
    if (mwi > sigPeak) {
        sigPeak = mwi;                    // fast rise
    } else {
        sigPeak  *= 0.996f;               // slow decay (~0.4% per sample)
    }

    // Only update noise estimate when clearly below QRS territory
    if (mwi < 0.4f * sigPeak) {
        if (mwi > noisePeak) noisePeak = mwi;
        else noisePeak *= 0.992f;
    }

    // Threshold sits 25% of the way up from noise floor to signal peak
    // More conservative than the original (was 15%) → fewer false positives
    threshold = noisePeak + 0.25f * (sigPeak - noisePeak);

    // ── Candidate peak tracking ────────────────────────────────
    uint32_t nowMs = millis();
    bool inRefractory = (nowMs - lastBeatMs) < REFRACTORY_MS;

    if (!inCandidate) {
        // Rising edge: first sample crossing threshold
        if (!inRefractory && mwi > threshold) {
            inCandidate = true;
            candPeak = mwi;
        }
    } else {
        // Track peak while MWI is still rising
        if (mwi > candPeak) candPeak = mwi;

        // Falling edge: MWI dropped back below threshold → confirmed beat
        if (mwi < threshold) {
            inCandidate = false;
            if (!inRefractory) {
                uint32_t rr = nowMs - lastBeatMs;

                // RR validation: physiological range 300–1500 ms (40–200 BPM)
                if (rr >= MIN_RR_MS && rr <= MAX_RR_MS && lastBeatMs > 0) {
                    instBPM = 60000.0f / (float)rr;

                    // Additional sanity: reject obvious outliers
                    // If new RR deviates more than 40% from last median, skip
                    float medBPM = computeMedianBPM();
                    bool outlier = (medBPM > 0 && rrCount >= 3 &&
                                    (instBPM > medBPM * 1.40f || instBPM < medBPM * 0.60f));

                    if (!outlier) {
                        rrBuf[rrIdx % RR_BUF_SIZE] = rr;
                        rrIdx++;
                        if (rrCount < RR_BUF_SIZE) rrCount++;
                        avgBPM = computeMedianBPM();
                        shared_inst_bpm = (int)instBPM;
                        shared_avg_bpm  = (int)avgBPM;
                    }
                    // Regardless of outlier, update signal peak with this beat
                    sigPeak = 0.75f * candPeak + 0.25f * sigPeak;
                } else if (rr < MIN_RR_MS) {
                    // Too short: definitely noise, update noise peak
                    noisePeak = 0.75f * candPeak + 0.25f * noisePeak;
                }
                lastBeatMs = nowMs;
            }
        }
    }
    return x;
}

// ================================================================
// CORE 0: WiFi Transmitter Task (10 Hz)
// ================================================================
void TaskWiFi(void* pv) {
    while (WiFi.status() != WL_CONNECTED) { vTaskDelay(200 / portTICK_PERIOD_MS); }
    Serial.print("WiFi connected! IP: ");
    Serial.println(WiFi.localIP());

    char buf[600];
    int16_t localBatch[ECG_BATCH_MAX];
    const bool useHttps = (strncmp(SERVER_URL, "https://", 8) == 0);
    WiFiClientSecure secureClient;
    if (useHttps) secureClient.setInsecure();

    HTTPClient http;
    http.setReuse(true);
    http.setTimeout(4000);
    bool httpReady = false;
    int lastHttpCode = 0;

    for (;;) {
        if (WiFi.status() == WL_CONNECTED) {
            uint8_t count = 0;
            portENTER_CRITICAL(&ecgMux);
            count = ecgBatchCount;
            if (count > 0) {
                memcpy(localBatch, ecgBatch, count * sizeof(int16_t));
                ecgBatchCount = 0;
            }
            portEXIT_CRITICAL(&ecgMux);

            int pos = snprintf(buf, sizeof(buf), "{\"ecg\":[");
            if (count == 0) {
                pos += snprintf(buf + pos, sizeof(buf) - pos, "%d", shared_ecg);
            } else {
                for (uint8_t i = 0; i < count && pos < (int)sizeof(buf) - 80; i++) {
                    pos += snprintf(buf + pos, sizeof(buf) - pos, "%s%d", (i > 0 ? "," : ""), localBatch[i]);
                }
            }
            snprintf(buf + pos, sizeof(buf) - pos,
                "],\"inst_bpm\":%d,\"avg_bpm\":%d,\"gsr\":%d,\"leads_off\":%d}",
                shared_inst_bpm, shared_avg_bpm,
                shared_gsr, shared_leads_off ? 1 : 0);

            if (!httpReady) {
                httpReady = useHttps
                    ? http.begin(secureClient, SERVER_URL)
                    : http.begin(SERVER_URL);
            }
            if (httpReady) {
                http.addHeader("Content-Type", "application/json");
                if (API_KEY[0] != '\0') {
                    http.addHeader("X-API-Key", API_KEY);
                }
                int code = http.POST(buf);
                if (code != lastHttpCode) {
                    Serial.printf("[HTTP] POST %s -> %d\n", SERVER_URL, code);
                    lastHttpCode = code;
                }
                if (code <= 0) {
                    http.end();
                    httpReady = false;
                }
            }
        } else {
            if (httpReady) {
                http.end();
                httpReady = false;
            }
            WiFi.reconnect();
        }
        vTaskDelay(WIFI_INTERVAL_MS / portTICK_PERIOD_MS);
    }
}

// ================================================================
// SETUP
// ================================================================
void setup() {
    Serial.begin(115200);
    delay(500);
    Serial.println("==================================");
    Serial.println("  Cognitive Load Monitor v7");
    Serial.println("  Pan-Tompkins BPM (Precision)");
    Serial.println("==================================");

    analogReadResolution(12);
    analogSetAttenuation(ADC_11db);
    pinMode(LO_PLUS,  INPUT_PULLDOWN);
    pinMode(LO_MINUS, INPUT_PULLDOWN);

    WiFi.begin(WIFI_SSID, WIFI_PASS);
    Serial.print("  Connecting to WiFi");
    for (int i = 0; i < 20 && WiFi.status() != WL_CONNECTED; i++) {
        delay(500); Serial.print(".");
    }
    Serial.println();

    xTaskCreatePinnedToCore(TaskWiFi, "WiFiTask", 12288, NULL, 1, NULL, 0);

    Serial.println("  >> Place electrodes — detecting beats...");
    Serial.println("  ECG,LeadOff,InstBPM,AvgBPM,GSR");
}

// ================================================================
// LOOP — Core 1: 250 Hz micros() sampling (crash-safe, no ISR)
// ================================================================
void loop() {
    static uint32_t lastSampleUs = micros();
    static uint32_t lastPrintMs  = 0;
    static uint32_t lastDiagMs   = 0;

    uint32_t nowUs = micros();

    // ── 250 Hz sample gate ──────────────────────────────────────
    if ((nowUs - lastSampleUs) >= SAMPLE_INTERVAL_US) {
        lastSampleUs += SAMPLE_INTERVAL_US;

        uint16_t ecgRaw = (uint16_t)analogRead(ECG_PIN);
        int      gsrRaw = analogRead(GSR_PIN);

        shared_ecg = ecgRaw;

        // Lead-off checked every sample
        updateLeadOff();

        // GSR EMA smoothing
        gsrEMA = GSR_EMA_ALPHA * (float)gsrRaw + (1.0f - GSR_EMA_ALPHA) * gsrEMA;
        shared_gsr = (int)gsrEMA;

        // Full Pan-Tompkins pipeline (BPM detection)
        processSample(ecgRaw);

        // Clean display ECG pipeline @ 250 Hz -> downsample to 125 Hz
        float dispVal = 0.0f;
        if (!leadOff) {
            float dh = dispHpf.process((float)ecgRaw - 2048.0f);
            dispMaSum -= dispMaBuf[dispMaIdx];
            dispMaBuf[dispMaIdx] = dh;
            dispMaSum += dh;
            dispMaIdx = (dispMaIdx + 1) % 5;
            dispVal = dispLpf.process(dispMaSum * 0.2f);
        }

        static uint8_t ecgDownsample = 0;
        if ((++ecgDownsample & 1) == 0) {
            int16_t cleanEcg = leadOff
                ? 2048
                : (int16_t)constrain((int)(2048.0f + dispVal), 0, 4095);
            portENTER_CRITICAL(&ecgMux);
            if (ecgBatchCount < ECG_BATCH_MAX) {
                ecgBatch[ecgBatchCount++] = cleanEcg;
            }
            portEXIT_CRITICAL(&ecgMux);
        }
    }

    uint32_t nowMs = millis();

    // ── Serial debug @ 10 Hz ─────────────────────────────────────
    if (nowMs - lastPrintMs >= 100) {
        lastPrintMs = nowMs;
        Serial.printf("%d,%d,%d,%d,%d\n",
            shared_ecg,
            shared_leads_off ? 1 : 0,
            shared_inst_bpm,
            shared_avg_bpm,
            shared_gsr
        );
    }

    // ── Diagnostics every 5 s ─────────────────────────────────────
    if (nowMs - lastDiagMs >= 5000) {
        lastDiagMs = nowMs;
        Serial.println("----------------------------");
        Serial.printf("  Lead   : %s\n",   leadOff ? "OFF" : "ON");
        Serial.printf("  ECG ADC: %d\n",   shared_ecg);
        Serial.printf("  Thresh : %.1f  SigPeak: %.1f  NoisePeak: %.1f\n",
                      threshold, sigPeak, noisePeak);
        Serial.printf("  Inst   : %d BPM\n", shared_inst_bpm);
        Serial.printf("  Avg    : %d BPM  (n=%d)\n", shared_avg_bpm, rrCount);
        Serial.printf("  GSR EMA: %d\n",  shared_gsr);
        Serial.println("----------------------------");
    }
}
