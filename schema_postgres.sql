-- Supabase / PostgreSQL Schema for Cognitive Load Monitor
-- Paste and run this once in Supabase Dashboard -> SQL Editor -> New query.

CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password TEXT NOT NULL,
    calibration_gsr REAL DEFAULT 0,
    calibration_bpm REAL DEFAULT 0,
    calibration_blinks REAL DEFAULT 0,
    last_calibration_date TEXT DEFAULT 'Never Calibrated'
);

CREATE TABLE IF NOT EXISTS sessions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
    timestamp TEXT,
    final_status TEXT
);

CREATE TABLE IF NOT EXISTS telemetry_data (
    id SERIAL PRIMARY KEY,
    session_id INTEGER REFERENCES sessions(id) ON DELETE CASCADE,
    time_offset INTEGER,
    ear REAL,
    moe REAL,
    gsr REAL,
    ecg REAL DEFAULT 0,
    bpm REAL DEFAULT 0,
    stress_index REAL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_telemetry_session ON telemetry_data(session_id, time_offset);

-- Recommended security once you use SUPABASE_SERVICE_ROLE_KEY on Render/Railway:
-- Enabling RLS blocks public anon browser/API reads while your backend service_role key continues working.
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE telemetry_data ENABLE ROW LEVEL SECURITY;
