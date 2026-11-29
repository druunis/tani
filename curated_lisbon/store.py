import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from .dialogue import ATTRIBUTES, TRANSLATIONS

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, lang TEXT, accepted INTEGER NOT NULL DEFAULT 0,
    zone TEXT, username TEXT, editing INTEGER, edit_field TEXT, replace_photo INTEGER
);
CREATE TABLE IF NOT EXISTS listings (
    id INTEGER PRIMARY KEY, seller INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'draft', title TEXT, description TEXT,
    price INTEGER, zone TEXT NOT NULL, curator INTEGER, reason TEXT,
    published TEXT, expires TEXT, submission INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS one_draft ON listings(seller)
    WHERE status = 'draft';
CREATE TABLE IF NOT EXISTS photos (
    listing INTEGER NOT NULL REFERENCES listings(id),
    message INTEGER NOT NULL, file TEXT NOT NULL,
    PRIMARY KEY (listing, message)
);
CREATE TABLE IF NOT EXISTS reviews (
    listing INTEGER NOT NULL REFERENCES listings(id), curator INTEGER NOT NULL,
    decision TEXT NOT NULL, reason TEXT, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reservations (
    listing INTEGER PRIMARY KEY REFERENCES listings(id),
    buyer INTEGER NOT NULL REFERENCES users(id), expires TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS favourites (
    buyer INTEGER NOT NULL REFERENCES users(id), listing INTEGER NOT NULL REFERENCES listings(id),
    PRIMARY KEY (buyer, listing)
);
CREATE TABLE IF NOT EXISTS reports (
    listing INTEGER NOT NULL REFERENCES listings(id), buyer INTEGER NOT NULL REFERENCES users(id),
    created TEXT NOT NULL, PRIMARY KEY (listing, buyer)
);
CREATE TABLE IF NOT EXISTS curator_input (
    curator INTEGER PRIMARY KEY, listing INTEGER NOT NULL REFERENCES listings(id),
    submission INTEGER NOT NULL, action TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS offsets (
    bot TEXT PRIMARY KEY, next_update INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY, recipient INTEGER NOT NULL REFERENCES users(id),
    listing INTEGER NOT NULL REFERENCES listings(id), decision TEXT NOT NULL,
    reason TEXT, sent INTEGER NOT NULL DEFAULT 0
);
"""


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            user_columns = {column["name"] for column in db.execute("PRAGMA table_info(users)")}
            if "edit_field" not in user_columns:
                db.execute("ALTER TABLE users ADD COLUMN edit_field TEXT")
            if "replace_photo" not in user_columns:
                db.execute("ALTER TABLE users ADD COLUMN replace_photo INTEGER")
            photo_columns = {column["name"] for column in db.execute("PRAGMA table_info(photos)")}
            if "processed" not in photo_columns:
                db.execute("ALTER TABLE photos ADD COLUMN processed TEXT")
            if "cover" not in photo_columns:
                db.execute("ALTER TABLE photos ADD COLUMN cover INTEGER NOT NULL DEFAULT 0")
            for name in ("preview_token", "preview_file"):
                if name not in photo_columns:
                    db.execute(f"ALTER TABLE photos ADD COLUMN {name} TEXT")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(listings)")}
            for name in (*ATTRIBUTES, *TRANSLATIONS):
                if name not in columns:
                    db.execute(f"ALTER TABLE listings ADD COLUMN {name} TEXT")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def now():
        return datetime.now(UTC).isoformat()

    @staticmethod
    def review(db, listing, curator, decision, reason, submission):
        now = datetime.now(UTC)
        published = now.isoformat() if decision == "published" else None
        expires = (now + timedelta(days=30)).isoformat() if published else None
        updated = db.execute(
            """UPDATE listings SET status=?, curator=?, reason=?, published=?, expires=?
               WHERE id=? AND status='pending' AND submission=? RETURNING seller""",
            (decision, curator, reason, published, expires, listing, submission),
        ).fetchone()
        if updated is None:
            return False
        db.execute("INSERT INTO reviews VALUES (?, ?, ?, ?, ?)",
                   (listing, curator, decision, reason, now.isoformat()))
        db.execute(
            "INSERT INTO notifications(recipient, listing, decision, reason) VALUES (?, ?, ?, ?)",
            (updated["seller"], listing, decision, reason),
        )
        return True
