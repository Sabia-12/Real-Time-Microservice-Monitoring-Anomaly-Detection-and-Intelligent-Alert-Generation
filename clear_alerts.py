"""Back up SQLite DB and clear old alerts, incidents, and anomalies for a clean start."""

import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from backend.app.db.session import DEFAULT_DB_PATH


def clear_database(db_path: Path = DEFAULT_DB_PATH) -> Path:
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.with_name(f"{db_path.name}.bak.{ts}")
    shutil.copy2(db_path, backup_path)

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        alerts_del = cur.execute("DELETE FROM alerts").rowcount
        incidents_del = cur.execute("DELETE FROM incidents").rowcount
        anomalies_del = cur.execute("DELETE FROM anomalies").rowcount
        cur.execute("UPDATE services SET status = 'Healthy', fault_type = NULL")
        conn.commit()
    finally:
        conn.close()

    print(
        f"Backup: {backup_path}\n"
        f"Cleared: {alerts_del} alerts, {incidents_del} incidents, {anomalies_del} anomalies; reset services to Healthy."
    )
    return backup_path


if __name__ == "__main__":
    clear_database()
