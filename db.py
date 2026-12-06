# db.py — Unified database layer supporting:
#   1. Supabase REST API (SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY / SUPABASE_ANON_KEY)
#   2. Direct PostgreSQL (DATABASE_URL or DB_HOST)
#   3. Local SQLite (cognitive_load.db) fallback when no cloud config is set
import os
import sqlite3
from pathlib import Path
import requests

try:
    import psycopg2
    import psycopg2.extras
    _HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = None
    _HAS_PSYCOPG2 = False


def _load_dotenv_file():
    """Load key=value pairs from .env if present (works even without python-dotenv)."""
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
        return
    except ImportError:
        pass

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


_load_dotenv_file()

SQLITE_PATH = str(Path(__file__).resolve().parent / "cognitive_load.db")
DBError = (
    (sqlite3.Error, psycopg2.Error, requests.RequestException, RuntimeError)
    if _HAS_PSYCOPG2
    else (sqlite3.Error, requests.RequestException, RuntimeError)
)

_http_session = requests.Session()


def _get_supabase_config():
    """Return (rest_url, key, key_type) if SUPABASE_URL + service/anon key are set."""
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    service_key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
    anon_key = os.environ.get("SUPABASE_ANON_KEY", "").strip()
    if url and (service_key or anon_key):
        key = service_key or anon_key
        key_type = "service_role" if service_key else "anon"
        return f"{url}/rest/v1", key, key_type
    return None


def _get_pg_config():
    """Return PostgreSQL connection kwargs if configured via DATABASE_URL or DB_HOST."""
    url = os.environ.get("DATABASE_URL", "").strip()
    if url:
        if url.startswith("postgres://"):
            url = "postgresql://" + url[len("postgres://"):]
        kwargs = {"dsn": url, "connect_timeout": 10}
        if "sslmode=" not in url and "localhost" not in url and "127.0.0.1" not in url:
            kwargs["sslmode"] = os.environ.get("DB_SSLMODE", "require")
        return kwargs

    host = os.environ.get("DB_HOST", "").strip()
    if host:
        return {
            "host": host,
            "port": int(os.environ.get("DB_PORT", "5432")),
            "dbname": os.environ.get("DB_NAME", "postgres"),
            "user": os.environ.get("DB_USER", "postgres"),
            "password": os.environ.get("DB_PASSWORD", ""),
            "connect_timeout": 10,
            "sslmode": os.environ.get(
                "DB_SSLMODE",
                "disable" if host in ("localhost", "127.0.0.1") else "require",
            ),
        }

    return None


def backend_mode():
    """Return active backend: 'supabase_api', 'postgresql', or 'sqlite'."""
    if _get_supabase_config() is not None:
        return "supabase_api"
    if _get_pg_config() is not None:
        return "postgresql"
    return "sqlite"


def is_postgres():
    """Return True when using a cloud PostgreSQL/Supabase backend."""
    return backend_mode() in ("supabase_api", "postgresql")


def backend_label():
    """Human-readable label for startup logs."""
    mode = backend_mode()
    if mode == "supabase_api":
        _, _, key_type = _get_supabase_config()
        return f"Supabase REST API ({key_type} key)"
    if mode == "postgresql":
        return "PostgreSQL (Direct Connection)"
    return "SQLite (local cognitive_load.db)"


def _sb_request(method, table, params=None, payload=None, extra_headers=None):
    cfg = _get_supabase_config()
    if cfg is None:
        raise RuntimeError("Supabase API is not configured.")
    base_url, key, _ = cfg
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    resp = _http_session.request(
        method,
        f"{base_url}/{table}",
        params=params,
        json=payload,
        headers=headers,
        timeout=10,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Supabase API error ({resp.status_code}): {resp.text}")
    if resp.text.strip():
        return resp.json()
    return None


def _sql_connect(dict_rows=False):
    pg_cfg = _get_pg_config()
    if pg_cfg is not None:
        if not _HAS_PSYCOPG2:
            raise RuntimeError(
                "DATABASE_URL/DB_HOST is set, but psycopg2-binary is not installed."
            )
        conn = psycopg2.connect(**pg_cfg)
        return conn, True, dict_rows
    conn = sqlite3.connect(SQLITE_PATH)
    if dict_rows:
        conn.row_factory = sqlite3.Row
    return conn, False, dict_rows


def _sql_exec(query, params=(), fetch=None, dict_rows=False, return_id=False):
    conn, is_pg, _ = _sql_connect(dict_rows=dict_rows)
    try:
        if is_pg:
            sql = query.replace("?", "%s")
            factory = psycopg2.extras.RealDictCursor if dict_rows else None
            cur = conn.cursor(cursor_factory=factory)
            if return_id:
                cur.execute(sql + " RETURNING id", params)
                row = cur.fetchone()
                res = row["id"] if isinstance(row, dict) else row[0]
            else:
                cur.execute(sql, params)
                if fetch == "one":
                    r = cur.fetchone()
                    res = dict(r) if (r is not None and dict_rows) else r
                elif fetch == "all":
                    rows = cur.fetchall()
                    res = [dict(r) for r in rows] if dict_rows else rows
                else:
                    res = None
        else:
            cur = conn.cursor()
            cur.execute(query, params)
            if return_id:
                res = cur.lastrowid
            elif fetch == "one":
                r = cur.fetchone()
                res = dict(r) if (r is not None and dict_rows) else r
            elif fetch == "all":
                rows = cur.fetchall()
                res = [dict(r) for r in rows] if dict_rows else rows
            else:
                res = None
        if fetch is None:
            conn.commit()
        return res
    except Exception:
        if fetch is None:
            conn.rollback()
        raise
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────────
# PUBLIC DATA OPERATIONS (uniform across Supabase API / PG / SQLite)
# ─────────────────────────────────────────────────────────────────

def ensure_schema():
    """Verify or create required tables for the active database backend."""
    mode = backend_mode()
    if mode == "supabase_api":
        try:
            _sb_request("GET", "users", params={"select": "id", "limit": "1"})
        except Exception as exc:
            print(
                f"[DB] Supabase table check note: {exc}\n"
                "[DB] If tables do not exist yet, paste schema_postgres.sql into Supabase -> SQL Editor and Run."
            )
        return

    if mode == "postgresql":
        _sql_exec("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                calibration_gsr REAL DEFAULT 0,
                calibration_bpm REAL DEFAULT 0,
                calibration_blinks REAL DEFAULT 0,
                last_calibration_date TEXT DEFAULT 'Never Calibrated'
            )
        """)
        _sql_exec("""
            CREATE TABLE IF NOT EXISTS sessions (
                id SERIAL PRIMARY KEY,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                timestamp TEXT,
                final_status TEXT
            )
        """)
        _sql_exec("""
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
            )
        """)
        _sql_exec("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)")
        _sql_exec("CREATE INDEX IF NOT EXISTS idx_telemetry_session ON telemetry_data(session_id, time_offset)")
    else:
        _sql_exec("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                calibration_gsr REAL DEFAULT 0,
                calibration_bpm REAL DEFAULT 0,
                calibration_blinks REAL DEFAULT 0,
                last_calibration_date TEXT DEFAULT 'Never Calibrated'
            )
        """)
        _sql_exec("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                timestamp TEXT,
                final_status TEXT
            )
        """)
        _sql_exec("""
            CREATE TABLE IF NOT EXISTS telemetry_data (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER,
                time_offset INTEGER,
                ear REAL,
                moe REAL,
                gsr REAL,
                ecg REAL DEFAULT 0,
                bpm REAL DEFAULT 0,
                stress_index REAL DEFAULT 0
            )
        """)


def check_health():
    if backend_mode() == "supabase_api":
        _sb_request("GET", "users", params={"select": "id", "limit": "1"})
        return True
    _sql_exec("SELECT 1", fetch="one")
    return True


def get_user_by_username(username):
    if backend_mode() == "supabase_api":
        rows = _sb_request(
            "GET", "users",
            params={"username": f"eq.{username}", "select": "*", "limit": "1"},
        )
        return rows[0] if rows else None
    return _sql_exec("SELECT * FROM users WHERE username=?", (username,), fetch="one", dict_rows=True)


def create_user(username, password_hash):
    if backend_mode() == "supabase_api":
        rows = _sb_request(
            "POST", "users",
            payload={"username": username, "password": password_hash},
            extra_headers={"Prefer": "return=representation"},
        )
        return rows[0]["id"] if rows else None
    return _sql_exec(
        "INSERT INTO users (username, password) VALUES (?, ?)",
        (username, password_hash),
        return_id=True,
    )


def get_user_by_id(user_id):
    if backend_mode() == "supabase_api":
        rows = _sb_request(
            "GET", "users",
            params={"id": f"eq.{user_id}", "select": "*", "limit": "1"},
        )
        return rows[0] if rows else {}
    return _sql_exec("SELECT * FROM users WHERE id=?", (user_id,), fetch="one", dict_rows=True) or {}


def get_user_calibration(user_id):
    if backend_mode() == "supabase_api":
        rows = _sb_request(
            "GET", "users",
            params={"id": f"eq.{user_id}", "select": "calibration_bpm,calibration_gsr", "limit": "1"},
        )
        if not rows:
            return None
        return (rows[0].get("calibration_bpm") or 0, rows[0].get("calibration_gsr") or 0)
    return _sql_exec(
        "SELECT calibration_bpm, calibration_gsr FROM users WHERE id=?",
        (user_id,),
        fetch="one",
    )


def update_calibration(user_id, bpm, gsr, blinks, timestamp):
    if backend_mode() == "supabase_api":
        _sb_request(
            "PATCH", "users",
            params={"id": f"eq.{user_id}"},
            payload={
                "calibration_bpm": bpm,
                "calibration_gsr": gsr,
                "calibration_blinks": blinks,
                "last_calibration_date": timestamp,
            },
        )
        return
    _sql_exec(
        """UPDATE users
           SET calibration_bpm = ?, calibration_gsr = ?,
               calibration_blinks = ?, last_calibration_date = ?
           WHERE id = ?""",
        (bpm, gsr, blinks, timestamp, user_id),
    )


def clear_calibration(user_id):
    if backend_mode() == "supabase_api":
        _sb_request(
            "PATCH", "users",
            params={"id": f"eq.{user_id}"},
            payload={
                "calibration_bpm": 0,
                "calibration_gsr": 0,
                "calibration_blinks": 0,
                "last_calibration_date": "Never Calibrated",
            },
        )
        return
    _sql_exec(
        """UPDATE users
           SET calibration_bpm = 0, calibration_gsr = 0,
               calibration_blinks = 0,
               last_calibration_date = 'Never Calibrated'
           WHERE id = ?""",
        (user_id,),
    )


def create_session(user_id, timestamp):
    if backend_mode() == "supabase_api":
        rows = _sb_request(
            "POST", "sessions",
            payload={"user_id": user_id, "timestamp": timestamp, "final_status": "RECORDING"},
            extra_headers={"Prefer": "return=representation"},
        )
        return rows[0]["id"]
    return _sql_exec(
        "INSERT INTO sessions (user_id, timestamp, final_status) VALUES (?, ?, ?)",
        (user_id, timestamp, "RECORDING"),
        return_id=True,
    )


def complete_session(session_id):
    if backend_mode() == "supabase_api":
        _sb_request(
            "PATCH", "sessions",
            params={"id": f"eq.{session_id}"},
            payload={"final_status": "COMPLETED"},
        )
        return
    _sql_exec("UPDATE sessions SET final_status='COMPLETED' WHERE id=?", (session_id,))


def get_sessions_by_user(user_id):
    if user_id is None:
        return []
    if backend_mode() == "supabase_api":
        return _sb_request(
            "GET", "sessions",
            params={"user_id": f"eq.{user_id}", "select": "*", "order": "id.desc"},
        ) or []
    return _sql_exec(
        "SELECT * FROM sessions WHERE user_id = ? ORDER BY id DESC",
        (user_id,),
        fetch="all",
        dict_rows=True,
    )


def insert_telemetry(session_id, time_offset, ear, moe, gsr, ecg, bpm, stress_index):
    if backend_mode() == "supabase_api":
        _sb_request(
            "POST", "telemetry_data",
            payload={
                "session_id": session_id,
                "time_offset": time_offset,
                "ear": ear,
                "moe": moe,
                "gsr": gsr,
                "ecg": ecg,
                "bpm": bpm,
                "stress_index": stress_index,
            },
        )
        return
    _sql_exec(
        """INSERT INTO telemetry_data
           (session_id, time_offset, ear, moe, gsr, ecg, bpm, stress_index)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (session_id, time_offset, ear, moe, gsr, ecg, bpm, stress_index),
    )


def get_session_telemetry(session_id):
    if backend_mode() == "supabase_api":
        return _sb_request(
            "GET", "telemetry_data",
            params={"session_id": f"eq.{session_id}", "select": "*", "order": "time_offset.asc"},
        ) or []
    return _sql_exec(
        "SELECT * FROM telemetry_data WHERE session_id = ? ORDER BY time_offset ASC",
        (session_id,),
        fetch="all",
        dict_rows=True,
    )
