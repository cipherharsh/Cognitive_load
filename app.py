# app.py — Cognitive Load Monitor v7 FINAL
from flask import Flask, render_template, Response, jsonify, request, redirect, url_for, session
from werkzeug.security import generate_password_hash, check_password_hash
import os, math, datetime, threading, time, csv
from io import StringIO
from collections import deque
import db

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'pbl_academic_key_2026')

ENABLE_LOCAL_CAMERA = os.environ.get('ENABLE_LOCAL_CAMERA', 'true').strip().lower() in ('1', 'true', 'yes')
DEVICE_API_KEY = os.environ.get('DEVICE_API_KEY', '').strip()

if ENABLE_LOCAL_CAMERA:
    try:
        import cv2
        import mediapipe as mp
    except ImportError as exc:
        print(f"[CAM] Local camera disabled (missing dependency: {exc})")
        ENABLE_LOCAL_CAMERA = False
        cv2 = None
        mp = None
else:
    cv2 = None
    mp = None

# --- CONFIGURATION ---
config = {
    "CAMERA_INDEX": 0,
    "EAR_THRESHOLD": 0.25,
    "CONSECUTIVE_FRAMES": 1,
    "MIN_OPEN_FRAMES_AFTER_BLINK": 3,
    "MOE_THRESHOLD": 1.0
}

# --- GLOBALS ---
show_mesh          = False
recording          = False
current_session_id = None
tick_count         = 0

# ── Calibration cache ────────────────────────────────────────────────────────
_active_user_id  = None
_active_cal_bpm  = 0
_active_cal_gsr  = 0

# ── Auto-session state ────────────────────────────────────────────────────────
_leads_were_off      = True
_manual_session_stop = False
_check_auto_resume   = False

# Circular ECG waveform buffer — stores last ~4 seconds @ 125 Hz = 500 points
ECG_WAVEFORM_MAXLEN = 500
ecg_waveform_buffer = deque(maxlen=ECG_WAVEFORM_MAXLEN)

system_metrics = {
    "ear": 0.0,
    "mar": 0.0,
    "moe": 0.0,
    "blinks": 0,
    "gsr": 0,
    "gsr_kohm": 0.0,
    "ecg": 0,
    "inst_bpm": 0,
    "bpm": 0,
    "bpm_state": "NO SIGNAL",
    "stress_index": 0,
    "leads_off": 1,
    "fatigue_time": 0,
    "fatigue_active": False
}

# --- MEDIAPIPE SETUP (local webcam mode only) ---
LEFT_EYE  = [362, 385, 387, 263, 373, 380]
RIGHT_EYE = [33, 160, 158, 133, 153, 144]

if ENABLE_LOCAL_CAMERA:
    mp_face_mesh = mp.solutions.face_mesh
    face_mesh    = mp_face_mesh.FaceMesh(
        max_num_faces=1,
        refine_landmarks=True,
        min_detection_confidence=0.5,
        min_tracking_confidence=0.5
    )
else:
    mp_face_mesh = None
    face_mesh    = None

# Blink & drowsiness tracking
blink_counter       = 0
frames_closed       = 0
frames_open         = 0
is_blink_active     = False
_eyes_closed_since  = None
_open_ear_baseline  = 0.30
_fatigue_accum_sec  = 0.0
_last_fatigue_ts    = None


def _get_ear_threshold():
    # Adapts gently if a user's natural open EAR is wider than average,
    # while preserving 0.25 as the minimum threshold.
    return max(config["EAR_THRESHOLD"], min(0.32, _open_ear_baseline * 0.78))


def _reset_fatigue_state():
    global _eyes_closed_since, _fatigue_accum_sec, _last_fatigue_ts
    _eyes_closed_since = None
    _fatigue_accum_sec = 0.0
    _last_fatigue_ts = None
    system_metrics['fatigue_time'] = 0
    system_metrics['fatigue_active'] = False


def _update_fatigue_state(ear, moe=None):
    global _eyes_closed_since, _open_ear_baseline, _fatigue_accum_sec, _last_fatigue_ts
    now = time.time()
    if moe is None:
        moe = system_metrics.get('moe', 0.0)

    if ear > 0:
        thresh = _get_ear_threshold()
        if ear < thresh:
            if _eyes_closed_since is None:
                _eyes_closed_since = now
        else:
            _eyes_closed_since = None
            _open_ear_baseline = (_open_ear_baseline * 0.85) + (ear * 0.15)
    else:
        _eyes_closed_since = None

    is_yawn_fatigue = moe >= config["MOE_THRESHOLD"]
    is_drowsy_eyes = (
        _eyes_closed_since is not None
        and (now - _eyes_closed_since) >= 0.6
    )
    active = bool(is_yawn_fatigue or is_drowsy_eyes)
    system_metrics['fatigue_active'] = active

    if active:
        if _last_fatigue_ts is not None:
            dt = min(1.5, max(0.0, now - _last_fatigue_ts))
            _fatigue_accum_sec += dt
            system_metrics['fatigue_time'] = int(_fatigue_accum_sec)
        _last_fatigue_ts = now
    else:
        _last_fatigue_ts = None


def calc_dist(p1, p2):
    return math.hypot(p1.x - p2.x, p1.y - p2.y)


def get_ear(eye, lms):
    v1 = calc_dist(lms[eye[1]], lms[eye[5]])
    v2 = calc_dist(lms[eye[2]], lms[eye[4]])
    h  = calc_dist(lms[eye[0]], lms[eye[3]])
    return (v1 + v2) / (2.0 * h) if h > 0 else 0


def gsr_raw_to_kohm(raw_adc, vcc=3.3, ref_resistor_kohm=10.0):
    if raw_adc <= 0:
        return 2000.0
    v_adc = (raw_adc / 4095.0) * vcc
    if v_adc <= 0:
        return 2000.0
    r_skin = ref_resistor_kohm * ((vcc / v_adc) - 1.0)
    return round(max(1.0, min(2000.0, r_skin)), 1)


def compute_stress_index(bpm, gsr_raw, moe, cal_bpm=0, cal_gsr=0, leads_off=0):
    # Preserve core 40% BPM + 40% GSR + 20% MOE fusion; use personal calibrated
    # baselines when available, or documented population defaults (70 BPM, 2000 ADC).
    base_bpm = cal_bpm if cal_bpm > 30 else 70.0
    base_gsr = cal_gsr if cal_gsr > 100 else 2000.0

    if bpm > 0 and leads_off == 0:
        bpm_ratio = bpm / base_bpm
        if bpm_ratio >= 1.10:
            bpm_score = min(100.0, (bpm_ratio - 1.0) * 200.0)
            bpm_state = "ELEVATED"
        elif bpm_ratio <= 0.85:
            bpm_score = min(100.0, (0.85 - bpm_ratio) * 300.0)
            bpm_state = "LOW"
        else:
            bpm_score = 0.0
            bpm_state = "NORMAL"
    else:
        bpm_score = 0.0
        bpm_state = "NO SIGNAL"

    if gsr_raw > 100 and base_gsr > 0:
        gsr_ratio = gsr_raw / base_gsr
        gsr_score = max(0.0, min(100.0, (gsr_ratio - 1.0) * 200.0))
    else:
        gsr_score = 0.0

    moe_score = max(0.0, min(100.0, max(0.0, (moe - 0.5) / 1.5) * 100.0))

    stress = (bpm_score * 0.40) + (gsr_score * 0.40) + (moe_score * 0.20)
    return round(min(100.0, max(0.0, stress)), 1), bpm_state


# ─────────────────────────────────────────────────────────────────
# CAMERA — SINGLETON BACKGROUND THREAD
#
# FIX: Previously, generate_frames() opened cv2.VideoCapture() on
# every request to /video_feed. Each page refresh or reconnect
# spawned a new capture object without releasing the old one,
# causing the camera to lock up after 1-2 refreshes.
#
# Solution: one dedicated thread owns the camera for the entire
# lifetime of the process. It continuously captures frames and
# encodes them into a shared JPEG byte buffer (_camera_frame).
# The /video_feed route reads from that buffer in a tight loop —
# it never touches the camera directly.
# ─────────────────────────────────────────────────────────────────

_JPEG_PARAMS   = [cv2.IMWRITE_JPEG_QUALITY, 50] if ENABLE_LOCAL_CAMERA else []
_TARGET_FPS    = 25
_camera_frame  = None          # latest encoded JPEG bytes
_camera_lock   = threading.Lock()


def camera_capture_thread():
    """
    Runs once at startup as a daemon thread.
    Owns the sole cv2.VideoCapture instance.
    Writes encoded JPEG frames to _camera_frame under _camera_lock.
    Auto-recovers if the camera drops or fails.
    """
    global _camera_frame
    global show_mesh, system_metrics
    global frames_closed, frames_open, blink_counter, is_blink_active

    mesh_frame_ctr = 0
    last_face_landmarks = None

    while True:
        # ── Open camera (retry loop) ──────────────────────────────
        cap = cv2.VideoCapture(config["CAMERA_INDEX"])
        if not cap.isOpened():
            print("[CAM] Cannot open camera — retrying in 2s")
            time.sleep(2)
            continue

        cap.set(cv2.CAP_PROP_FRAME_WIDTH,  640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        cap.set(cv2.CAP_PROP_FPS,          _TARGET_FPS)
        cap.set(cv2.CAP_PROP_BUFFERSIZE,   1)
        print("[CAM] Camera opened successfully")

        consecutive_failures = 0

        while True:
            success, frame = cap.read()
            if not success:
                consecutive_failures += 1
                if consecutive_failures > 30:
                    # Camera truly dropped — release and reopen
                    print("[CAM] Too many read failures — reopening camera")
                    cap.release()
                    break
                time.sleep(0.05)
                continue

            consecutive_failures = 0
            frame = cv2.flip(frame, 1)

            # ── MediaPipe on every other frame ────────────────────
            mesh_frame_ctr += 1
            if mesh_frame_ctr % 2 == 0:
                rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                rgb.flags.writeable = False
                results = face_mesh.process(rgb)
                rgb.flags.writeable = True

                if results.multi_face_landmarks:
                    last_face_landmarks = results.multi_face_landmarks
                    for face_landmarks in results.multi_face_landmarks:
                        lms = face_landmarks.landmark

                        left_ear  = get_ear(LEFT_EYE, lms)
                        right_ear = get_ear(RIGHT_EYE, lms)
                        ear = (left_ear + right_ear) / 2.0
                        mar = (calc_dist(lms[13], lms[14]) /
                               calc_dist(lms[78], lms[308])
                               if calc_dist(lms[78], lms[308]) > 0 else 0)
                        moe = mar / ear if ear > 0 else 0

                        system_metrics["ear"] = round(ear, 3)
                        system_metrics["mar"] = round(mar, 3)
                        system_metrics["moe"] = round(moe, 3)
                        _update_fatigue_state(ear, moe)

                        if ear < config["EAR_THRESHOLD"]:
                            frames_closed += 1
                            frames_open    = 0
                            if frames_closed >= config["CONSECUTIVE_FRAMES"] and not is_blink_active:
                                is_blink_active = True
                        else:
                            frames_open   += 1
                            frames_closed  = 0
                            if frames_open >= config["MIN_OPEN_FRAMES_AFTER_BLINK"] and is_blink_active:
                                blink_counter += 1
                                system_metrics["blinks"] = blink_counter
                                is_blink_active = False
                else:
                    last_face_landmarks = None

            if show_mesh and last_face_landmarks:
                for face_landmarks in last_face_landmarks:
                    mp.solutions.drawing_utils.draw_landmarks(
                        frame, face_landmarks,
                        mp_face_mesh.FACEMESH_TESSELATION,
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(0, 255, 0), thickness=1, circle_radius=1),
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(0, 255, 0), thickness=1, circle_radius=1)
                    )
                    # Eyes and lips in white
                    mp.solutions.drawing_utils.draw_landmarks(
                        frame, face_landmarks,
                        mp_face_mesh.FACEMESH_LIPS,
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(255, 255, 255), thickness=1, circle_radius=1),
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(255, 255, 255), thickness=1, circle_radius=1)
                    )
                    mp.solutions.drawing_utils.draw_landmarks(
                        frame, face_landmarks,
                        mp_face_mesh.FACEMESH_LEFT_EYE,
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(255, 255, 255), thickness=1, circle_radius=1),
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(255, 255, 255), thickness=1, circle_radius=1)
                    )
                    mp.solutions.drawing_utils.draw_landmarks(
                        frame, face_landmarks,
                        mp_face_mesh.FACEMESH_RIGHT_EYE,
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(255, 255, 255), thickness=1, circle_radius=1),
                        mp.solutions.drawing_utils.DrawingSpec(
                            color=(255, 255, 255), thickness=1, circle_radius=1)
                    )

            # ── HUD overlay ───────────────────────────────────────
            overlay = frame.copy()
            cv2.rectangle(overlay, (0, 0), (640, 62), (0, 0, 0), -1)
            cv2.addWeighted(overlay, 0.45, frame, 0.55, 0, frame)

            bpm_v  = system_metrics['bpm']
            gsr_v  = system_metrics['gsr']
            ear_v  = system_metrics['ear']
            moe_v  = system_metrics['moe']
            blk_v  = system_metrics['blinks']
            fat_v  = system_metrics['fatigue_time']
            state  = system_metrics.get('bpm_state', '')

            cv2.putText(frame, f" EAR {ear_v:.3f}   MOE {moe_v:.3f}   BLINKS {blk_v}",
                        (4, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (0, 255, 120), 1, cv2.LINE_AA)
            bpm_color = (0, 220, 255) if state == "NORMAL" else (0, 80, 255) if state == "ELEVATED" else (255, 180, 0)
            cv2.putText(frame, f" BPM {bpm_v} [{state}]   GSR {gsr_v}   FATIGUE {fat_v}s",
                        (4, 48), cv2.FONT_HERSHEY_SIMPLEX, 0.52, bpm_color, 1, cv2.LINE_AA)

            # ── Encode and store in shared buffer ─────────────────
            ret, buffer = cv2.imencode('.jpg', frame, _JPEG_PARAMS)
            if ret:
                with _camera_lock:
                    _camera_frame = buffer.tobytes()

        # If inner loop breaks, cap was already released — outer loop reopens
        time.sleep(1)


def generate_frames():
    """
    Generator consumed by /video_feed.
    Reads from the shared _camera_frame buffer — never touches the camera.
    Multiple simultaneous browser connections all read the same buffer safely.
    """
    while True:
        with _camera_lock:
            frame = _camera_frame

        if frame is None:
            # Camera not ready yet — send a blank frame placeholder
            time.sleep(0.05)
            continue

        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + frame + b'\r\n')

        # Pace the stream to ~25 FPS (40ms per frame)
        time.sleep(1.0 / _TARGET_FPS)


# Start the singleton camera thread only when local webcam mode is enabled
if ENABLE_LOCAL_CAMERA:
    threading.Thread(target=camera_capture_thread, daemon=True, name="CameraThread").start()
else:
    print("[CAM] Cloud mode active (ENABLE_LOCAL_CAMERA=false) — local webcam skipped")

try:
    db.ensure_schema()
except Exception as exc:
    print(f"[DB] Startup schema init deferred/failed: {exc}")


# ─────────────────────────────────────────────────────────────────
# BACKGROUND: DB recorder (every 1s) + fatigue accumulator
# ─────────────────────────────────────────────────────────────────

def record_data():
    global recording, current_session_id, tick_count, system_metrics

    while True:
        try:
            _update_fatigue_state(system_metrics.get('ear', 0.0), system_metrics.get('moe', 0.0))

            if recording and current_session_id:
                try:
                    db.insert_telemetry(
                        current_session_id, tick_count,
                        system_metrics['ear'], system_metrics['moe'],
                        system_metrics['gsr'], system_metrics['ecg'],
                        system_metrics['bpm'], system_metrics['stress_index']
                    )
                except db.DBError:
                    pass
                tick_count += 1
        except Exception as exc:
            print(f"[RECORDER] Loop error: {exc}")

        time.sleep(1)


threading.Thread(target=record_data, daemon=True).start()


# ─────────────────────────────────────────────────────────────────
# ROUTES
# ─────────────────────────────────────────────────────────────────

@app.route('/')
def home():
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        u = request.form['username']
        p = request.form['password']
        user = db.get_user_by_username(u)
        if user and check_password_hash(user['password'], p):
            session['user_id']   = user['id']
            session['username']  = user['username']
            return redirect(url_for('dashboard'))
        return render_template('login.html', error="ACCESS DENIED")
    return render_template('login.html')


@app.route('/logout')
def logout():
    global recording, current_session_id, _active_user_id
    if recording and current_session_id:
        try:
            db.complete_session(current_session_id)
            recording = False
            print(f"[SESSION] Closed session {current_session_id} on logout")
        except Exception as e:
            print(f"[SESSION] Logout close error: {e}")
    session.pop('user_id', None)
    session.pop('username', None)
    _active_user_id = None
    return redirect(url_for('login'))


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        u = request.form['username']
        p = generate_password_hash(request.form['password'])
        try:
            db.create_user(u, p)
            return redirect(url_for('login'))
        except Exception:
            return render_template('register.html', error="USERNAME EXISTS")
    return render_template('register.html')


@app.route('/dashboard')
def dashboard():
    global _active_user_id, _active_cal_bpm, _active_cal_gsr, _manual_session_stop, _check_auto_resume
    if 'user_id' not in session:
        return redirect(url_for('login'))
    user_data = db.get_user_by_id(session['user_id'])

    _active_user_id      = session['user_id']
    _active_cal_bpm      = user_data.get('calibration_bpm', 0) or 0
    _active_cal_gsr      = user_data.get('calibration_gsr', 0) or 0
    _manual_session_stop = False
    _check_auto_resume   = True

    return render_template(
        'index.html',
        username=session['username'],
        user=user_data,
        local_camera=ENABLE_LOCAL_CAMERA,
    )


# ─── SENSOR DATA RECEIVER (ESP32 POSTs here) ───────────────────
def _check_device_key():
    if DEVICE_API_KEY and request.headers.get('X-API-Key', '').strip() != DEVICE_API_KEY:
        return False
    return True


@app.route('/api/sensor_data', methods=['POST'])
def sensor_data():
    global system_metrics, ecg_waveform_buffer
    global _leads_were_off, _manual_session_stop, _check_auto_resume
    global recording, current_session_id, tick_count, blink_counter, is_blink_active
    global _active_cal_bpm, _active_cal_gsr

    if not _check_device_key():
        return jsonify({"status": "unauthorized"}), 401

    data = request.json
    if not data:
        return jsonify({"status": "no data"}), 200

    if _active_user_id:
        try:
            row = db.get_user_calibration(_active_user_id)
            if row:
                _active_cal_bpm = row[0] or 0
                _active_cal_gsr = row[1] or 0
        except Exception:
            pass

    raw_ecg   = data.get('ecg', 0)
    avg_bpm   = data.get('avg_bpm', 0)
    inst_bpm  = data.get('inst_bpm', 0)
    raw_gsr   = data.get('gsr', 0)
    leads_off = data.get('leads_off', 1)

    system_metrics['bpm']       = avg_bpm
    system_metrics['inst_bpm']  = inst_bpm
    system_metrics['gsr']       = raw_gsr
    system_metrics['gsr_kohm']  = gsr_raw_to_kohm(raw_gsr)
    system_metrics['leads_off'] = leads_off

    if isinstance(raw_ecg, list):
        ecg_waveform_buffer.extend(raw_ecg)
        system_metrics['ecg'] = raw_ecg[-1] if raw_ecg else 2048
    else:
        ecg_waveform_buffer.append(raw_ecg)
        system_metrics['ecg'] = raw_ecg

    leads_just_connected = (_leads_were_off and leads_off == 0)
    should_auto_start = (leads_just_connected or (_check_auto_resume and leads_off == 0))
    _check_auto_resume = False

    if should_auto_start and _active_user_id and not recording and not _manual_session_stop:
        try:
            tick_count = 0; blink_counter = 0; is_blink_active = False
            _reset_fatigue_state()
            system_metrics['blinks'] = 0
            ecg_waveform_buffer.clear()
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            current_session_id = db.create_session(_active_user_id, ts)
            recording = True
            print(f"[AUTO] Session {current_session_id} started for user {_active_user_id}")
        except Exception as e:
            print(f"[AUTO] Start error: {e}")

    _leads_were_off = (leads_off == 1)

    stress, bpm_state = compute_stress_index(
        bpm=avg_bpm,
        gsr_raw=raw_gsr,
        moe=system_metrics.get('moe', 0.0),
        cal_bpm=_active_cal_bpm,
        cal_gsr=_active_cal_gsr,
        leads_off=leads_off
    )
    system_metrics['stress_index'] = stress
    system_metrics['bpm_state']    = bpm_state

    return jsonify({"status": "success"}), 200


# ─── METRICS ENDPOINT (Dashboard polls every 50ms) ───────────
@app.route('/api/metrics')
def metrics():
    global _active_user_id, _active_cal_bpm, _active_cal_gsr
    if _active_user_id is None and 'user_id' in session:
        user_data = db.get_user_by_id(session['user_id'])
        if user_data:
            _active_user_id = session['user_id']
            _active_cal_bpm = user_data.get('calibration_bpm', 0) or 0
            _active_cal_gsr = user_data.get('calibration_gsr', 0) or 0

    resp = system_metrics.copy()
    resp['ecg_buffer'] = list(ecg_waveform_buffer)
    ecg_waveform_buffer.clear()
    return jsonify(resp)


# ─── CLOSE SESSION ON TAB CLOSE / PAGE UNLOAD ──────────────────
@app.route('/api/close_session', methods=['POST'])
def close_session():
    global recording, current_session_id
    if recording and current_session_id:
        try:
            db.complete_session(current_session_id)
            recording = False
            print(f"[SESSION] Closed session {current_session_id} via tab-close beacon")
        except Exception as e:
            print(f"[SESSION] Beacon close error: {e}")
    return '', 204


@app.route('/api/toggle_mesh', methods=['POST'])
def toggle_mesh():
    global show_mesh
    show_mesh = request.get_json().get('show_mesh', False)
    return jsonify({"status": "success"})


@app.route('/api/session_control', methods=['POST'])
def session_control():
    global recording, current_session_id, tick_count, blink_counter
    global system_metrics, is_blink_active, _manual_session_stop

    if 'user_id' not in session:
        return jsonify({"status": "not logged in"}), 401

    action = request.get_json().get('action')
    if action == 'start':
        recording        = True
        tick_count       = 0
        blink_counter    = 0
        is_blink_active  = False
        _manual_session_stop = False
        _reset_fatigue_state()
        system_metrics['blinks'] = 0
        ecg_waveform_buffer.clear()

        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        current_session_id = db.create_session(session['user_id'], timestamp)

    elif action == 'stop' and current_session_id:
        recording = False
        _manual_session_stop = True
        db.complete_session(current_session_id)

    return jsonify({"status": "success", "session_id": current_session_id})


@app.route('/api/calibrate', methods=['POST'])
def calibrate():
    global _active_user_id, _active_cal_bpm, _active_cal_gsr
    data = request.json
    now  = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if 'user_id' in session:
        cal_bpm = data.get('bpm', 0)
        cal_gsr = data.get('gsr', 0)
        db.update_calibration(
            session['user_id'],
            cal_bpm,
            cal_gsr,
            data.get('blinks', 0),
            now,
        )
        _active_user_id = session['user_id']
        _active_cal_bpm = cal_bpm or 0
        _active_cal_gsr = cal_gsr or 0
        stress, bpm_state = compute_stress_index(
            bpm=system_metrics.get('bpm', 0),
            gsr_raw=system_metrics.get('gsr', 0),
            moe=system_metrics.get('moe', 0.0),
            cal_bpm=_active_cal_bpm,
            cal_gsr=_active_cal_gsr,
            leads_off=system_metrics.get('leads_off', 1),
        )
        system_metrics['stress_index'] = stress
        system_metrics['bpm_state'] = bpm_state
    return jsonify({"status": "Calibrated Successfully", "timestamp": now})


@app.route('/api/delete_calibration', methods=['POST'])
def delete_calibration():
    global _active_cal_bpm, _active_cal_gsr
    if 'user_id' in session:
        db.clear_calibration(session['user_id'])
        _active_cal_bpm = 0
        _active_cal_gsr = 0
        system_metrics['stress_index'] = 0.0
    return jsonify({"status": "Deleted"})


@app.route('/api/export_session', methods=['GET'])
def export_session():
    si = StringIO()
    cw = csv.writer(si)
    cw.writerow([
        'Timestamp', 'ECG (Raw ADC)', 'Inst BPM', 'Avg BPM',
        'GSR (Raw ADC)', 'GSR (kΩ)', 'Stress Index (%)',
        'EAR', 'MOE', 'Total Blinks', 'Fatigue Time (s)'
    ])
    cw.writerow([
        datetime.datetime.now().strftime("%H:%M:%S"),
        system_metrics['ecg'],
        system_metrics['inst_bpm'],
        system_metrics['bpm'],
        system_metrics['gsr'],
        system_metrics['gsr_kohm'],
        system_metrics['stress_index'],
        system_metrics['ear'],
        system_metrics['moe'],
        system_metrics['blinks'],
        system_metrics['fatigue_time']
    ])
    output = Response(si.getvalue(), mimetype="text/csv")
    output.headers["Content-Disposition"] = "attachment; filename=Biometric_Export.csv"
    return output


@app.route('/api/sessions')
def get_sessions():
    res = db.get_sessions_by_user(session.get('user_id'))
    for s in res:
        if s['id'] != current_session_id and s['final_status'] == 'RECORDING':
            s['final_status'] = 'COMPLETED'
    return jsonify(res)


@app.route('/api/session_graph/<int:sid>')
def session_graph(sid):
    return jsonify(db.get_session_telemetry(sid))


@app.route('/api/facial_metrics', methods=['POST'])
def facial_metrics():
    if 'user_id' not in session and not _check_device_key():
        return jsonify({"status": "unauthorized"}), 401
    data = request.json or {}
    for key in ('ear', 'mar', 'moe'):
        if key in data:
            system_metrics[key] = round(float(data[key]), 3)
    if 'ear' in data or 'moe' in data:
        _update_fatigue_state(system_metrics.get('ear', 0.0), system_metrics.get('moe', 0.0))
    if 'blink_delta' in data:
        system_metrics['blinks'] += int(data['blink_delta'])
    elif 'blinks' in data:
        system_metrics['blinks'] = int(data['blinks'])
    stress, bpm_state = compute_stress_index(
        bpm=system_metrics.get('bpm', 0),
        gsr_raw=system_metrics.get('gsr', 0),
        moe=system_metrics.get('moe', 0.0),
        cal_bpm=_active_cal_bpm,
        cal_gsr=_active_cal_gsr,
        leads_off=system_metrics.get('leads_off', 1),
    )
    system_metrics['stress_index'] = stress
    system_metrics['bpm_state'] = bpm_state
    return jsonify({"status": "success"}), 200


@app.route('/health', methods=['GET', 'HEAD'])
def health():
    try:
        db.check_health()
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500
    return jsonify({
        "status": "ok",
        "database": db.backend_mode(),
        "local_camera": ENABLE_LOCAL_CAMERA,
        "db_connected": True,
    })


@app.route('/ping', methods=['GET', 'HEAD'])
def ping():
    """Lightweight keep-alive endpoint for cron-job.org (keeps Render + Supabase awake)."""
    db_ok = True
    try:
        db.check_health()
    except Exception:
        db_ok = False
    return jsonify({
        "status": "alive",
        "db_ok": db_ok,
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
    }), 200


@app.route('/video_feed')
def video_feed():
    if not ENABLE_LOCAL_CAMERA:
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360">'
            '<rect width="640" height="360" fill="#0a0a0a"/>'
            '<rect x="16" y="16" width="608" height="328" fill="none" stroke="#00ff88" stroke-width="2" stroke-dasharray="8 6"/>'
            '<text x="320" y="165" fill="#00ff88" font-family="monospace" font-size="20" font-weight="bold" text-anchor="middle">'
            'CLOUD MODE — LOCAL WEBCAM DISABLED'
            '</text>'
            '<text x="320" y="198" fill="#cccccc" font-family="monospace" font-size="13" text-anchor="middle">'
            'ESP32 ECG/GSR telemetry &amp; Supabase DB active'
            '</text>'
            '</svg>'
        )
        return Response(svg, mimetype='image/svg+xml')
    # generate_frames() reads from the shared _camera_frame buffer.
    # No camera is opened here — safe to call on every refresh/reconnect.
    return Response(generate_frames(),
                    mimetype='multipart/x-mixed-replace; boundary=frame')


if __name__ == '__main__':
    import logging
    print(f"* Database backend: {db.backend_label()}")
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.ERROR)
    print("* Running on http://127.0.0.1:5000")
    app.run(host='0.0.0.0', port=5000, threaded=True)