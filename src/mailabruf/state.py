# SPDX-License-Identifier: GPL-2.0-or-later
"""Local record of already downloaded messages (one SQLite file per account)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from mailabruf.mailinfo import MailSummary

_SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (
    name        TEXT PRIMARY KEY,
    uidvalidity INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    folder      TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    uid         INTEGER NOT NULL,
    message_id  TEXT,
    path        TEXT,
    status      TEXT NOT NULL CHECK (status IN ('saved', 'duplicate')),
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (folder, uidvalidity, uid)
);
CREATE INDEX IF NOT EXISTS idx_messages_message_id ON messages (message_id);
CREATE TABLE IF NOT EXISTS spam_moves (
    message_id TEXT PRIMARY KEY,
    moved_at   TEXT NOT NULL,
    sender     TEXT NOT NULL,
    subject    TEXT NOT NULL,
    reasons    TEXT NOT NULL,
    confirmed  INTEGER NOT NULL DEFAULT 0
);
"""

# Columns added after the first release; existing databases are migrated on open.
_ADDED_COLUMNS = {
    "received": "TEXT",
    "subject": "TEXT",
    "sender": "TEXT",
    "recipients": "TEXT",
    "summarized": "INTEGER NOT NULL DEFAULT 0",
    "pdf_status": "TEXT",
    "pdf_error": "TEXT",
    "suspicion": "TEXT",
    "suspicion_key": "TEXT",
    "quarantined_at": "TEXT",
}

MessageKey = tuple[str, int, int]


@dataclass(frozen=True)
class FolderSummary:
    folder: str
    saved: int
    duplicate: int
    last_fetched: str | None


@dataclass(frozen=True)
class SavedMessage:
    folder: str
    uidvalidity: int
    uid: int
    path: str
    received: str | None
    subject: str | None
    sender: str | None
    recipients: str | None
    pdf_status: str | None
    suspicion: str | None = None  # reasons, empty if there are none

    @property
    def key(self) -> MessageKey:
        return (self.folder, self.uidvalidity, self.uid)


@dataclass(frozen=True)
class SpamMove:
    moved_at: str
    sender: str
    subject: str
    reasons: str
    confirmed: bool


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)
        existing = {row[1] for row in self._db.execute("PRAGMA table_info(messages)")}
        with self._db:
            for column, definition in _ADDED_COLUMNS.items():
                if column not in existing:
                    self._db.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> State:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def uidvalidity(self, folder: str) -> int | None:
        row = self._db.execute("SELECT uidvalidity FROM folders WHERE name = ?", (folder,)).fetchone()
        return row[0] if row else None

    def set_uidvalidity(self, folder: str, uidvalidity: int) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO folders (name, uidvalidity) VALUES (?, ?) "
                "ON CONFLICT (name) DO UPDATE SET uidvalidity = excluded.uidvalidity",
                (folder, uidvalidity),
            )

    def known_uids(self, folder: str, uidvalidity: int) -> set[int]:
        rows = self._db.execute(
            "SELECT uid FROM messages WHERE folder = ? AND uidvalidity = ?", (folder, uidvalidity)
        )
        return {row[0] for row in rows}

    def has_message_id(self, message_id: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM messages WHERE message_id = ? LIMIT 1", (message_id,)
        ).fetchone()
        return row is not None

    def record(
        self,
        folder: str,
        uidvalidity: int,
        uid: int,
        message_id: str | None,
        path: str | None,
        status: str,
        received: datetime | None = None,
        summary: MailSummary | None = None,
    ) -> None:
        fetched_at = _now()
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO messages "
                "(folder, uidvalidity, uid, message_id, path, status, fetched_at, "
                "received, subject, sender, recipients, summarized) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    folder, uidvalidity, uid, message_id, path, status, fetched_at,
                    received.isoformat() if received else None,
                    summary.subject if summary else None,
                    summary.sender if summary else None,
                    summary.recipients if summary else None,
                    1 if summary else 0,
                ),
            )

    def unsummarized(self) -> list[tuple[MessageKey, str]]:
        """Saved messages without subject/sender/recipients (downloaded by older versions)."""
        rows = self._db.execute(
            "SELECT folder, uidvalidity, uid, path FROM messages "
            "WHERE status = 'saved' AND path IS NOT NULL AND summarized = 0"
        )
        return [((folder, uidvalidity, uid), path) for folder, uidvalidity, uid, path in rows]

    def set_summary(
        self, key: MessageKey, received: datetime | None, summary: MailSummary
    ) -> None:
        with self._db:
            self._db.execute(
                "UPDATE messages SET received = COALESCE(received, ?), subject = ?, sender = ?, "
                "recipients = ?, summarized = 1 WHERE folder = ? AND uidvalidity = ? AND uid = ?",
                (
                    received.isoformat() if received else None,
                    summary.subject, summary.sender, summary.recipients, *key,
                ),
            )

    def saved_messages(self) -> list[SavedMessage]:
        rows = self._db.execute(
            "SELECT folder, uidvalidity, uid, path, received, subject, sender, recipients, "
            "pdf_status, suspicion FROM messages "
            "WHERE status = 'saved' AND path IS NOT NULL AND quarantined_at IS NULL"
        )
        return [SavedMessage(*row) for row in rows]

    def set_pdf_status(self, key: MessageKey, status: str, error: str | None = None) -> None:
        with self._db:
            self._db.execute(
                "UPDATE messages SET pdf_status = ?, pdf_error = ? "
                "WHERE folder = ? AND uidvalidity = ? AND uid = ?",
                (status, error, *key),
            )

    def summary(self) -> list[FolderSummary]:
        rows = self._db.execute(
            "SELECT folder, SUM(status = 'saved' AND quarantined_at IS NULL), "
            "SUM(status = 'duplicate'), MAX(fetched_at) FROM messages GROUP BY folder ORDER BY folder"
        )
        return [FolderSummary(*row) for row in rows]

    # --- assessment ---

    def unassessed(self, fingerprint: str) -> list[tuple[MessageKey, str, str | None]]:
        """Archived messages without a verdict of the current rules."""
        rows = self._db.execute(
            "SELECT folder, uidvalidity, uid, path, message_id FROM messages "
            "WHERE status = 'saved' AND path IS NOT NULL AND quarantined_at IS NULL "
            "AND suspicion_key IS NOT ?",
            (fingerprint,),
        )
        return [((folder, validity, uid), path, mid) for folder, validity, uid, path, mid in rows]

    def set_suspicions(self, verdicts: list[tuple[MessageKey, str]], fingerprint: str) -> None:
        """Store the reasons; PDFs with an outdated warning are created again."""
        with self._db:
            self._db.executemany(
                "UPDATE messages SET suspicion = ?1, suspicion_key = ?2, "
                "pdf_status = CASE WHEN COALESCE(suspicion, '') = ?1 THEN pdf_status END "
                "WHERE folder = ?3 AND uidvalidity = ?4 AND uid = ?5",
                [(reasons, fingerprint, *key) for key, reasons in verdicts],
            )

    # --- messages moved to the spam folder by mailabruf ---

    def begin_move(self, message_id: str, sender: str, subject: str, reasons: str) -> None:
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO spam_moves VALUES (?, ?, ?, ?, ?, 0)",
                (message_id, _now(), sender, subject, reasons),
            )

    def confirm_move(self, message_id: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE spam_moves SET confirmed = 1 WHERE message_id = ?", (message_id,)
            )

    def cancel_move(self, message_id: str) -> None:
        with self._db:
            self._db.execute("DELETE FROM spam_moves WHERE message_id = ?", (message_id,))

    def moved_ids(self) -> set[str]:
        rows = self._db.execute("SELECT message_id FROM spam_moves WHERE confirmed = 1")
        return {row[0] for row in rows}

    def spam_moves(self) -> list[SpamMove]:
        rows = self._db.execute(
            "SELECT moved_at, sender, subject, reasons, confirmed FROM spam_moves "
            "ORDER BY moved_at, rowid"
        )
        return [SpamMove(*row[:4], bool(row[4])) for row in rows]

    # --- quarantine of archived messages ---

    def archived(self, message_id: str) -> list[tuple[MessageKey, str]]:
        return self._rows(
            "message_id = ? AND status = 'saved' AND path IS NOT NULL AND quarantined_at IS NULL",
            message_id,
        )

    def locations(self, message_id: str) -> list[MessageKey]:
        """All places where the message has been seen, including duplicates."""
        return [key for key, _ in self._rows("message_id = ?", message_id)]

    def quarantined(self, message_id: str) -> list[tuple[MessageKey, str | None]]:
        return self._rows("message_id = ? AND quarantined_at IS NOT NULL", message_id)

    def expired_quarantine(self, limit: datetime) -> list[tuple[MessageKey, str]]:
        return self._rows(
            "quarantined_at < ? AND path IS NOT NULL", limit.isoformat(timespec="seconds")
        )

    def quarantine_size(self) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM messages WHERE quarantined_at IS NOT NULL AND path IS NOT NULL"
        ).fetchone()
        return row[0]

    def quarantine(self, key: MessageKey, path: str) -> None:
        self._update(key, "quarantined_at = ?, path = ?, pdf_status = NULL", _now(), path)

    def clear_path(self, key: MessageKey) -> None:
        self._update(key, "path = NULL")

    def release(self, key: MessageKey) -> None:
        self._update(key, "status = 'duplicate', path = NULL, quarantined_at = NULL")

    def _rows(self, condition: str, value: str) -> list[tuple[MessageKey, str]]:
        rows = self._db.execute(
            f"SELECT folder, uidvalidity, uid, path FROM messages WHERE {condition}", (value,)
        )
        return [((folder, uidvalidity, uid), path) for folder, uidvalidity, uid, path in rows]

    def _update(self, key: MessageKey, assignment: str, *values: str) -> None:
        with self._db:
            self._db.execute(
                f"UPDATE messages SET {assignment} "
                "WHERE folder = ? AND uidvalidity = ? AND uid = ?",
                (*values, *key),
            )
