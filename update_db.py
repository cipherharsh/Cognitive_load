import sqlite3

def upgrade_database():
    print("Initializing Database Upgrade...")
    conn = sqlite3.connect('cognitive_load.db') 
    cursor = conn.cursor()
    
    # 1. Update the 'users' table for Baseline Calibration
    user_columns = [
        ("calibration_gsr", "REAL DEFAULT 0"),
        ("calibration_bpm", "REAL DEFAULT 0"),
        ("calibration_blinks", "REAL DEFAULT 0"),
        ("last_calibration_date", "TEXT DEFAULT 'Never Calibrated'")
    ]
    
    for col_name, col_type in user_columns:
        try:
            cursor.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
            print(f"✅ Added user column: {col_name}")
        except sqlite3.OperationalError:
            print(f"⏩ Column {col_name} already exists. Skipping safely.")

    # 2. Update the 'telemetry_data' table to record ECG, BPM, and Stress
    telemetry_columns = [
        ("ecg", "REAL DEFAULT 0"),
        ("bpm", "REAL DEFAULT 0"),
        ("stress_index", "REAL DEFAULT 0")
    ]

    for col_name, col_type in telemetry_columns:
        try:
            cursor.execute(f"ALTER TABLE telemetry_data ADD COLUMN {col_name} {col_type}")
            print(f"✅ Added telemetry column: {col_name}")
        except sqlite3.OperationalError:
            print(f"⏩ Column {col_name} already exists. Skipping safely.")
            
    conn.commit()
    conn.close()
    print("Database Upgrade Complete. 100% Ready for presentation!")

if __name__ == "__main__":
    upgrade_database()