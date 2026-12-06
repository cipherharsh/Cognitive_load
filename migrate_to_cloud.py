# migrate_to_cloud.py — Copy local SQLite (cognitive_load.db) data to Supabase
# Supports both:
#   1. Supabase REST API (SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY / SUPABASE_ANON_KEY)
#   2. Direct PostgreSQL (DATABASE_URL / DB_HOST)
import sqlite3
import sys
import db


def _migrate_via_supabase_api(src_cur):
    db.check_health()

    # 1. Users (map old SQLite id -> Supabase id by username)
    src_users = src_cur.execute(
        "SELECT id, username, password, calibration_gsr, calibration_bpm, "
        "calibration_blinks, last_calibration_date FROM users ORDER BY id"
    ).fetchall()

    existing_users = db._sb_request("GET", "users", params={"select": "id,username"}) or []
    uname_to_id = {u["username"]: u["id"] for u in existing_users}
    user_id_map = {}

    for uid, uname, pw, c_gsr, c_bpm, c_blk, c_date in src_users:
        if uname in uname_to_id:
            user_id_map[uid] = uname_to_id[uname]
        else:
            inserted = db._sb_request(
                "POST", "users",
                payload={
                    "username": uname,
                    "password": pw,
                    "calibration_gsr": c_gsr,
                    "calibration_bpm": c_bpm,
                    "calibration_blinks": c_blk,
                    "last_calibration_date": c_date,
                },
                extra_headers={"Prefer": "return=representation"},
            )
            user_id_map[uid] = inserted[0]["id"]
    print(f"Users synced via Supabase API: {len(user_id_map)}")

    # 2. Sessions (avoid duplicates by checking (user_id, timestamp))
    src_sessions = src_cur.execute(
        "SELECT id, user_id, timestamp, final_status FROM sessions ORDER BY id"
    ).fetchall()
    existing_sessions = db._sb_request("GET", "sessions", params={"select": "id,user_id,timestamp"}) or []
    sess_key_to_id = {(s["user_id"], s["timestamp"]): s["id"] for s in existing_sessions}
    session_id_map = {}
    new_session_ids = set()

    for sid, uid, ts, status in src_sessions:
        new_uid = user_id_map.get(uid)
        if not new_uid:
            continue
        key = (new_uid, ts)
        if key in sess_key_to_id:
            session_id_map[sid] = sess_key_to_id[key]
        else:
            inserted = db._sb_request(
                "POST", "sessions",
                payload={"user_id": new_uid, "timestamp": ts, "final_status": status},
                extra_headers={"Prefer": "return=representation"},
            )
            new_sid = inserted[0]["id"]
            session_id_map[sid] = new_sid
            new_session_ids.add(sid)
    print(f"Sessions synced via Supabase API: {len(session_id_map)} ({len(new_session_ids)} new)")

    # 3. Telemetry rows (only for newly created sessions to stay idempotent)
    if new_session_ids:
        src_tel = src_cur.execute(
            "SELECT session_id, time_offset, ear, moe, gsr, ecg, bpm, stress_index "
            "FROM telemetry_data ORDER BY id"
        ).fetchall()
        batch = []
        total = 0
        for sid, t_off, ear, moe, gsr, ecg, bpm, stress in src_tel:
            if sid not in new_session_ids:
                continue
            batch.append({
                "session_id": session_id_map[sid],
                "time_offset": t_off,
                "ear": ear,
                "moe": moe,
                "gsr": gsr,
                "ecg": ecg,
                "bpm": bpm,
                "stress_index": stress,
            })
            if len(batch) >= 500:
                db._sb_request("POST", "telemetry_data", payload=batch)
                total += len(batch)
                batch = []
        if batch:
            db._sb_request("POST", "telemetry_data", payload=batch)
            total += len(batch)
        print(f"Telemetry rows migrated via Supabase API: {total}")
    else:
        print("Telemetry rows migrated via Supabase API: 0 (sessions already existed)")


def _migrate_via_postgres(src_cur):
    import psycopg2.extras

    db.ensure_schema()
    dst, _, _ = db._sql_connect()
    dst_cur = dst.cursor()
    try:
        users = src_cur.execute(
            "SELECT id, username, password, calibration_gsr, calibration_bpm, "
            "calibration_blinks, last_calibration_date FROM users ORDER BY id"
        ).fetchall()
        if users:
            psycopg2.extras.execute_values(
                dst_cur,
                """
                INSERT INTO users (
                    id, username, password, calibration_gsr, calibration_bpm,
                    calibration_blinks, last_calibration_date
                ) VALUES %s
                ON CONFLICT (id) DO NOTHING
                """,
                users,
            )
        print(f"Users checked/migrated: {len(users)}")

        sessions = src_cur.execute(
            "SELECT id, user_id, timestamp, final_status FROM sessions ORDER BY id"
        ).fetchall()
        if sessions:
            psycopg2.extras.execute_values(
                dst_cur,
                """
                INSERT INTO sessions (id, user_id, timestamp, final_status)
                VALUES %s
                ON CONFLICT (id) DO NOTHING
                """,
                sessions,
            )
        print(f"Sessions checked/migrated: {len(sessions)}")

        telemetry = src_cur.execute(
            "SELECT id, session_id, time_offset, ear, moe, gsr, ecg, bpm, stress_index "
            "FROM telemetry_data ORDER BY id"
        ).fetchall()
        if telemetry:
            psycopg2.extras.execute_values(
                dst_cur,
                """
                INSERT INTO telemetry_data (
                    id, session_id, time_offset, ear, moe, gsr, ecg, bpm, stress_index
                ) VALUES %s
                ON CONFLICT (id) DO NOTHING
                """,
                telemetry,
                page_size=1000,
            )
        print(f"Telemetry rows checked/migrated: {len(telemetry)}")

        for tbl in ("users", "sessions", "telemetry_data"):
            dst_cur.execute(
                f"""
                SELECT setval(
                    pg_get_serial_sequence('{tbl}', 'id'),
                    COALESCE((SELECT MAX(id) FROM {tbl}), 1),
                    EXISTS(SELECT 1 FROM {tbl})
                )
                """
            )
        dst.commit()
    except Exception:
        dst.rollback()
        raise
    finally:
        dst.close()


def migrate():
    mode = db.backend_mode()
    if mode == "sqlite":
        print(
            "ERROR: Supabase is not configured yet.\n"
            "1. Copy .env.example to .env\n"
            "2. Fill in SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_ANON_KEY)\n"
            "3. Make sure you ran schema_postgres.sql in Supabase -> SQL Editor\n"
            "4. Re-run: py -3.10 migrate_to_cloud.py"
        )
        sys.exit(1)

    print(f"Migrating local SQLite data -> {db.backend_label()}...")
    src = sqlite3.connect(db.SQLITE_PATH)
    try:
        src_cur = src.cursor()
        if mode == "supabase_api":
            _migrate_via_supabase_api(src_cur)
        else:
            _migrate_via_postgres(src_cur)
        print("Migration complete! Your Supabase database is synced.")
    finally:
        src.close()


if __name__ == "__main__":
    migrate()
