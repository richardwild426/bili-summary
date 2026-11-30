"""Local checkpoints for one creator and durable per-chat delivery receipts."""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import sqlite3
import uuid


@contextmanager
def read_store(root: Path):
    uri = (root / "workflow.sqlite3").resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        db.close()


@contextmanager
def open_store(root: Path, owner: str):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("另一个任务正在使用此数据目录") from None
        db = sqlite3.connect(root / "workflow.sqlite3", isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs (
                    bvid TEXT PRIMARY KEY, day TEXT NOT NULL, title TEXT NOT NULL,
                    segments TEXT, report TEXT, images TEXT, status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    bvid TEXT NOT NULL, chat TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL, message_id TEXT, PRIMARY KEY (bvid, chat)
                );
            """)
            stored = db.execute("SELECT value FROM settings WHERE name='owner'").fetchone()
            if stored and stored[0] != owner:
                raise RuntimeError("该数据目录属于另一 B 站账号，请检查 BILI_UID 和数据目录")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('owner', ?)", (owner,))
            yield db
        finally:
            db.close()


def checkpoint(db, bvid, status, **artifacts):
    if not set(artifacts) <= {"segments", "report", "images"}:
        raise ValueError("Unknown checkpoint field")
    assignments = ["status=?"] + [f"{name}=?" for name in artifacts]
    values = [json.dumps(value, ensure_ascii=False) for value in artifacts.values()]
    db.execute(f"UPDATE jobs SET {', '.join(assignments)} WHERE bvid=?", (status, *values, bvid))


def delivery(db, bvid, chat):
    db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?, 'ready', NULL)",
               (bvid, chat, str(uuid.uuid4())))
    return db.execute("SELECT * FROM deliveries WHERE bvid=? AND chat=?", (bvid, chat)).fetchone()


def set_delivery(db, bvid, chat, status, message_id=None):
    db.execute("UPDATE deliveries SET status=?,message_id=? WHERE bvid=? AND chat=?",
               (status, message_id, bvid, chat))
