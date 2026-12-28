import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv()

DEFAULT_SETTINGS: dict[str, Any] = {
    "language": "auto",
    "voice": "warm",
    "speed": 1.0,
    "tone": "empathetic",
    "length": "short",
    "instructions": "",
}

VOICE_SPEAKERS = {
    "warm": "suhani",
    "bright": "simran",
    "calm": "ishita",
    "clear": "shreya",
}

DATABASE_PATH = Path(os.environ.get("ARIA_DATABASE_PATH", "data/aria.db"))


def connect_database() -> sqlite3.Connection:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def _connect() -> sqlite3.Connection:
    return connect_database()


def initialize_settings() -> None:
    with closing(_connect()) as connection, connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS aria_settings "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT OR IGNORE INTO aria_settings (id, value) VALUES (1, ?)",
            (json.dumps(DEFAULT_SETTINGS),),
        )


def load_settings() -> dict[str, Any]:
    initialize_settings()
    with closing(_connect()) as connection:
        row = connection.execute(
            "SELECT value FROM aria_settings WHERE id = 1"
        ).fetchone()
    if row is None:
        raise RuntimeError("Aria settings are missing from the database.")
    return json.loads(row["value"])


def save_settings(settings: dict[str, Any]) -> None:
    initialize_settings()
    with closing(_connect()) as connection, connection:
        connection.execute(
            "UPDATE aria_settings SET value = ? WHERE id = 1",
            (json.dumps(settings),),
        )
