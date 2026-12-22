# SPDX-License-Identifier: GPL-2.0-or-later
"""Full-text search over all saved messages (SQLite FTS5, one index for all accounts).

The index only contains data that can be read from the .eml files again, so it
may be deleted at any time.
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from mailabruf import mailtext
from mailabruf.mailtext import normalize
from mailabruf.output import Output

# Not *.sqlite3: that pattern is used for the state files of the accounts.
INDEX_NAME = "search.db"
MIN_TERM_LENGTH = 3  # the trigram tokenizer cannot find anything shorter
PROGRESS_STEP = 100

_SCHEMA_VERSION = 2
# The trigram tokenizer finds parts of words ("rechnung" in "Stromrechnung").
_SCHEMA = """
CREATE TABLE mails (
    id       INTEGER PRIMARY KEY,
    account  TEXT NOT NULL,
    path     TEXT NOT NULL UNIQUE,
    folder   TEXT NOT NULL,
    received TEXT,
    day      TEXT,
    suspicion TEXT NOT NULL
);
CREATE INDEX idx_mails_account ON mails (account);
CREATE VIRTUAL TABLE texts USING fts5 (
    subject, sender, recipients, body, attachments,
    tokenize = 'trigram remove_diacritics 1'
);
"""
_COLUMN_WEIGHTS = "10.0, 5.0, 2.0, 1.0, 1.0"

# Marks around matches. normalize() removes them from all indexed text.
MARK_START, MARK_END = "\x02", "\x03"
_MARKED = re.compile(f"{MARK_START}([^{MARK_END}]*){MARK_END}")
_SNIPPET_LENGTH = 180
_SNIPPET_LEAD = 50


class SearchError(Exception):
    """The search cannot be carried out; the message is meant for the user."""


@dataclass(frozen=True)
class IndexItem:
    path: Path
    folder: str
    received: datetime | None
    subject: str
    sender: str
    recipients: str
    suspicion: str = ""


@dataclass(frozen=True)
class Filters:
    account: str | None = None
    folder: str | None = None
    sender: str | None = None
    since: str | None = None  # first and last day, YYYY-MM-DD
    until: str | None = None
    suspicious: bool = False


@dataclass(frozen=True)
class Hit:
    account: str
    folder: str
    received: datetime | None
    sender: str
    recipients: str
    eml: Path
    pdf: Path | None
    # The following contain MARK_START / MARK_END around matches.
    subject: str
    snippet: str
    suspicion: str
    attachment: str | None  # name, if the snippet comes from an attachment


@dataclass(frozen=True)
class SearchResult:
    hits: list[Hit]
    total: int
    ignored_terms: list[str]


class SearchIndex:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Created here, because SQLite would make the file readable for others.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._db = sqlite3.connect(path, timeout=60)
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.create_function("fold", 1, _fold, deterministic=True)
            self._prepare_schema()
        except BaseException:
            self._db.close()
            raise

    def _prepare_schema(self) -> None:
        if self._version() == _SCHEMA_VERSION:
            return
        self._db.execute("BEGIN IMMEDIATE")
        with self._db:
            if self._version() == _SCHEMA_VERSION:  # another process was faster
                return
            self._db.execute("DROP TABLE IF EXISTS mails")
            self._db.execute("DROP TABLE IF EXISTS texts")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    self._db.execute(statement)
            self._db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")

    def _version(self) -> int:
        return self._db.execute("PRAGMA user_version").fetchone()[0]

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> SearchIndex:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM mails").fetchone()[0]

    def paths(self, account: str) -> dict[str, str]:
        """Indexed files with the reasons why they are suspicious."""
        rows = self._db.execute("SELECT path, suspicion FROM mails WHERE account = ?", (account,))
        return dict(rows.fetchall())

    def set_suspicion(self, path: str, suspicion: str) -> None:
        with self._db:
            self._db.execute("UPDATE mails SET suspicion = ? WHERE path = ?", (suspicion, path))

    def remove(self, paths: Iterable[str]) -> None:
        with self._db:
            for path in paths:
                self._db.execute(
                    "DELETE FROM texts WHERE rowid = (SELECT id FROM mails WHERE path = ?)", (path,)
                )
                self._db.execute("DELETE FROM mails WHERE path = ?", (path,))

    def add(self, account: str, item: IndexItem, text: mailtext.MailText) -> None:
        local = item.received.astimezone() if item.received else None
        # One line per attachment: name, tab, text. normalize() removes both separators.
        attachments = "\n".join(f"{a.name}\t{a.text}" for a in text.attachments)
        with self._db:
            cursor = self._db.execute(
                "INSERT INTO mails (account, path, folder, received, day, suspicion) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    account, str(item.path), item.folder,
                    local.isoformat() if local else None,
                    f"{local:%Y-%m-%d}" if local else None,
                    item.suspicion,
                ),
            )
            self._db.execute(
                "INSERT INTO texts (rowid, subject, sender, recipients, body, attachments) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    cursor.lastrowid, normalize(item.subject), normalize(item.sender),
                    normalize(item.recipients), text.body, attachments,
                ),
            )

    def search(self, query: str, filters: Filters = Filters(), limit: int = 20) -> SearchResult:
        terms = parse_query(query)
        usable = [t for t in terms if len(t) >= MIN_TERM_LENGTH]
        ignored = [t for t in terms if len(t) < MIN_TERM_LENGTH]
        if not usable:
            raise SearchError(f"search terms need at least {MIN_TERM_LENGTH} characters")

        conditions = ["texts MATCH ?"]
        values: list[object] = [" ".join('"' + t.replace('"', '""') + '"' for t in usable)]
        if filters.account:
            conditions.append("m.account = ?")
            values.append(filters.account)
        if filters.folder:
            folder = _fold(filters.folder).strip("/")
            conditions.append("(fold(m.folder) = ? OR instr(fold(m.folder), ?) = 1)")
            values += [folder, folder + "/"]
        if filters.sender:
            conditions.append("instr(fold(texts.sender), ?) > 0")
            values.append(_fold(filters.sender))
        if filters.since:
            conditions.append("m.day >= ?")
            values.append(filters.since)
        if filters.until:
            conditions.append("m.day <= ?")
            values.append(filters.until)
        if filters.suspicious:
            conditions.append("m.suspicion <> ''")
        source = f"FROM texts JOIN mails m ON m.id = texts.rowid WHERE {' AND '.join(conditions)}"

        total = self._db.execute(f"SELECT COUNT(*) {source}", values).fetchone()[0]
        marks = f"char({ord(MARK_START)}), char({ord(MARK_END)})"
        rows = self._db.execute(
            f"SELECT m.account, m.folder, m.received, m.path, m.suspicion, texts.sender, texts.recipients, "
            f"highlight(texts, 0, {marks}), highlight(texts, 3, {marks}), "
            f"highlight(texts, 4, {marks}) {source} "
            f"ORDER BY bm25(texts, {_COLUMN_WEIGHTS}), m.received DESC LIMIT ?",
            [*values, limit],
        )
        return SearchResult([_hit(*row) for row in rows], total, ignored)


def update_index(
    state_dir: Path, account: str, items: list[IndexItem], out: Output, *, rebuild: bool = False
) -> int:
    """Add new messages of an account, remove deleted ones; return the number added."""
    with SearchIndex(state_dir / INDEX_NAME) as index:
        known = index.paths(account)
        current = {str(item.path): item.suspicion for item in items}
        index.remove([path for path in known if rebuild or path not in current])
        if rebuild:
            known = {}
        for path, reasons in current.items():
            if known.get(path, reasons) != reasons:
                index.set_suspicion(path, reasons)

        pending = [item for item in items if str(item.path) not in known]
        added = 0
        without_pdftotext = 0
        for number, item in enumerate(pending, 1):
            try:
                text = mailtext.extract(item.path.read_bytes())
            except OSError as exc:
                out.warning(f"[{account}] cannot read {item.path}: {exc.strerror}")
                continue
            except Exception as exc:  # still findable by subject, sender and recipients
                out.warning(f"[{account}] no text from {item.path}: {type(exc).__name__}: {exc}")
                text = mailtext.MailText()
            for problem in text.problems:
                out.detail(f"[{account}] {item.path}: attachment not searchable: {problem}")
            without_pdftotext += text.pdftotext_missing
            index.add(account, item, text)
            added += 1
            if len(pending) > PROGRESS_STEP and number % PROGRESS_STEP == 0:
                out.info(f"[{account}] search index {number}/{len(pending)} …")
        if without_pdftotext:
            out.warning(
                f"[{account}] PDF attachments of {without_pdftotext} messages are not searchable: "
                "pdftotext not found (install poppler, then run 'mailabruf reindex')"
            )
    return added


def parse_query(query: str) -> list[str]:
    """Words and "quoted phrases"; a message has to contain all of them."""
    terms = [normalize(a or b) for a, b in re.findall(r'"([^"]*)"|([^\s"]+)', query)]
    return [t for t in terms if t]


def _fold(text: str | None) -> str:
    """Ignore case and accents, like the tokenizer does."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _hit(
    account: str, folder: str, received: str | None, path: str, suspicion: str, sender: str,
    recipients: str, subject: str, body: str, attachments: str,
) -> Hit:
    eml = Path(path)
    pdf = eml.with_suffix(".pdf")
    snippet, attachment = make_snippet(body), None
    if MARK_START not in snippet and MARK_START in attachments:
        line = max(attachments.split("\n"), key=_distinct_matches)
        name, _, text = line.partition("\t")
        attachment, snippet = name, make_snippet(text)
    return Hit(
        account=account, folder=folder,
        received=datetime.fromisoformat(received) if received else None,
        sender=sender, recipients=recipients, eml=eml, pdf=pdf if pdf.exists() else None,
        subject=subject, snippet=snippet, suspicion=suspicion, attachment=attachment,
    )


def _distinct_matches(text: str) -> int:
    return len({_fold(m) for m in _MARKED.findall(text)})


def make_snippet(text: str) -> str:
    """The passage with the most different matches, or the beginning of the text."""
    matches = [(m.start(), m.end(), _fold(m[1])) for m in _MARKED.finditer(text)]
    if not matches:
        return text[:_SNIPPET_LENGTH] + ("…" if len(text) > _SNIPPET_LENGTH else "")

    best, best_count = 0, 0
    for i, (start, _, _) in enumerate(matches):
        found = set()
        for match_start, _, word in matches[i:]:
            if match_start >= start + _SNIPPET_LENGTH - _SNIPPET_LEAD:
                break
            found.add(word)
        if len(found) > best_count:
            best, best_count = i, len(found)

    start = max(0, matches[best][0] - _SNIPPET_LEAD)
    end = start + _SNIPPET_LENGTH
    # Never cut through a marked match.
    for match_start, match_end, _ in matches:
        if match_start < start < match_end:
            start = match_start
        if match_start < end < match_end:
            end = match_end
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
