# SPDX-License-Identifier: GPL-2.0-or-later
"""Download new messages of one account into .eml files."""

from __future__ import annotations

import fcntl
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from mailabruf import mailinfo, search, spam, storage
from mailabruf.archive import ArchiveResult, folder_label, update_archive
from mailabruf.config import Account
from mailabruf.imap_client import Connection, ConnectionLost, Folder, ImapError
from mailabruf.output import Output
from mailabruf.state import State


@dataclass
class FolderResult:
    name: str
    new: int = 0
    duplicate: int = 0
    errors: int = 0
    spam: int = 0  # moved to the spam folder instead of being saved


@dataclass
class AccountResult:
    name: str
    folders: list[FolderResult] = field(default_factory=list)
    error: str | None = None
    locked: bool = False
    seconds: float = 0.0
    archive: ArchiveResult | None = None
    indexed: int = 0  # messages added to the search index
    quarantined: int = 0  # archived messages that turned out to be spam

    @property
    def new(self) -> int:
        return sum(f.new for f in self.folders)

    @property
    def duplicate(self) -> int:
        return sum(f.duplicate for f in self.folders)

    @property
    def errors(self) -> int:
        return sum(f.errors for f in self.folders)

    @property
    def spam(self) -> int:
        return sum(f.spam for f in self.folders)

    @property
    def failed(self) -> bool:
        archive_failed = self.archive is not None and (
            self.archive.pdf_failed > 0 or self.archive.pdf_unavailable is not None
        )
        return self.error is not None or self.errors > 0 or archive_failed


def format_counts(counts: FolderResult | AccountResult) -> str:
    text = f"{counts.new} new, {counts.duplicate} duplicate, {counts.errors} errors"
    return text + (f", {counts.spam} spam" if counts.spam else "")


@contextmanager
def account_lock(state_dir: Path, account: Account) -> Iterator[bool]:
    """Exclusive per-account lock; yields False if another run holds it."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / f"{account.name}.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def fetch_account(
    account: Account,
    state_dir: Path,
    out: Output,
    *,
    dry_run: bool = False,
    recheck_inbox: bool = False,
    connection_factory: Callable[[Account], Connection] = Connection,
) -> AccountResult:
    """Download new messages, then update PDFs, index.html and the search index.

    ``recheck_inbox``: also move spam that is already archived but still in the inbox.
    """
    result = AccountResult(account.name)
    started = time.monotonic()
    with account_lock(state_dir, account) as acquired:
        if not acquired:
            result.locked = True
            return result
        try:
            with State(state_dir / f"{account.name}.sqlite3") as state:
                try:
                    with connection_factory(account) as conn:
                        seen_ids: set[str] = set()
                        folders = conn.list_folders()
                        spam_folder = _spam_folder(account, folders, out)
                        for folder in folders:
                            if not folder.selectable or _excluded(account, folder):
                                continue
                            result.folders.append(
                                _fetch_folder(
                                    conn, state, account, folder, out, dry_run, seen_ids,
                                    spam_folder, recheck_inbox,
                                )
                            )
                        if account.sync_spam and spam_folder and not dry_run:
                            result.quarantined = spam.quarantine_spam(
                                conn, state, account, folders, spam_folder, out
                            )
                except ImapError as exc:
                    result.error = str(exc)
                # Runs without a connection, also after IMAP errors.
                if not dry_run:
                    if account.sync_spam:
                        spam.purge_quarantine(state)
                    result.archive = update_archive(account, state, out)
                    _update_search(account, state, state_dir, out, result)
        except (OSError, sqlite3.Error) as exc:
            result.error = f"local error: {exc}"
        finally:
            result.seconds = time.monotonic() - started
    return result


def rebuild_account(
    account: Account, state_dir: Path, out: Output, *, force: bool = False
) -> AccountResult:
    """Offline: retry failed PDFs (or re-render all with ``force``), update both indexes."""
    result = AccountResult(account.name)
    started = time.monotonic()
    with account_lock(state_dir, account) as acquired:
        if not acquired:
            result.locked = True
            return result
        try:
            with State(state_dir / f"{account.name}.sqlite3") as state:
                result.archive = update_archive(
                    account, state, out, retry_failed=True, force=force
                )
                _update_search(account, state, state_dir, out, result)
        except (OSError, sqlite3.Error) as exc:
            result.error = f"local error: {exc}"
        finally:
            result.seconds = time.monotonic() - started
    return result


def reindex_account(account: Account, state_dir: Path, out: Output) -> AccountResult:
    """Offline: read all messages again and rebuild their part of the search index."""
    result = AccountResult(account.name)
    started = time.monotonic()
    with account_lock(state_dir, account) as acquired:
        if not acquired:
            result.locked = True
            return result
        try:
            with State(state_dir / f"{account.name}.sqlite3") as state:
                _update_search(account, state, state_dir, out, result, rebuild=True)
        except (OSError, sqlite3.Error) as exc:
            result.error = f"local error: {exc}"
        finally:
            result.seconds = time.monotonic() - started
    return result


def _update_search(
    account: Account,
    state: State,
    state_dir: Path,
    out: Output,
    result: AccountResult,
    *,
    rebuild: bool = False,
) -> None:
    items = [
        search.IndexItem(
            path=Path(m.path),
            folder=folder_label(account, m),
            received=datetime.fromisoformat(m.received) if m.received else None,
            subject=m.subject or "",
            sender=m.sender or "",
            recipients=m.recipients or "",
            suspicion=m.suspicion or "",
        )
        for m in state.saved_messages()
        if Path(m.path).exists()
    ]
    try:
        result.indexed = search.update_index(state_dir, account.name, items, out, rebuild=rebuild)
    except (OSError, sqlite3.Error) as exc:
        message = f"search index: {exc}"
        result.error = f"{result.error}; {message}" if result.error else message


def _spam_folder(account: Account, folders: list[Folder], out: Output) -> Folder | None:
    """Target for spam, or None if spam is not handled or cannot be."""
    if not (account.move_spam or account.sync_spam):
        return None
    folder = spam.find_spam_folder(account, folders)
    if folder is None:
        out.warning(f"[{account.name}] no spam folder found, set 'spam_folder'")
    elif not _excluded(account, folder):
        out.warning(
            f"[{account.name}] spam is not handled: add "
            f"{storage.display_name(folder.name)!r} to 'exclude_folders'"
        )
        return None
    return folder


def _excluded(account: Account, folder: Folder) -> bool:
    excluded = set(account.exclude_folders)
    return folder.name in excluded or storage.display_name(folder.name) in excluded


def _fetch_folder(
    conn: Connection,
    state: State,
    account: Account,
    folder: Folder,
    out: Output,
    dry_run: bool,
    seen_ids: set[str],
    spam_folder: Folder | None = None,
    recheck_inbox: bool = False,
) -> FolderResult:
    display = storage.display_name(folder.name)
    prefix = f"[{account.name}] {display}"
    result = FolderResult(display)

    try:
        uidvalidity, exists = conn.examine(folder.name)
        stored = state.uidvalidity(folder.name)
        if stored is not None and stored != uidvalidity:
            out.warning(
                f"{prefix}: UIDVALIDITY changed ({stored} -> {uidvalidity}); "
                "messages are re-checked by Message-ID"
            )
        if stored != uidvalidity and not dry_run:
            state.set_uidvalidity(folder.name, uidvalidity)

        new_uids: list[int] = []
        if exists:
            known = state.known_uids(folder.name, uidvalidity)
            new_uids = [uid for uid in conn.search_uids() if uid not in known]
        headers = conn.fetch_headers(new_uids) if new_uids else {}
        if account.move_spam and spam_folder and exists and folder.name.upper() == "INBOX":
            candidates = conn.fetch_headers(conn.search_uids()) if recheck_inbox else headers
            moved = spam.move_spam(
                conn, state, account, folder, uidvalidity, candidates, spam_folder, out,
                dry_run=dry_run, include_archived=recheck_inbox,
            )
            result.spam = len(moved)
            new_uids = [uid for uid in new_uids if uid not in moved]
    except ConnectionLost:
        raise
    except ImapError as exc:
        out.error(f"{prefix}: {exc}")
        result.errors += 1
        return result

    target_dir = account.target_dir / storage.folder_path(folder.name, folder.delimiter)
    for uid in new_uids:
        info = headers.get(uid)
        if info is None:
            out.detail(f"{prefix}: UID {uid} disappeared from the server, skipped")
            continue
        message_id = info.message_id

        # Taken out of the archive as spam, but the user has moved it back.
        returned = bool(message_id and state.quarantined(message_id))
        if returned and not dry_run:
            spam.release(state, message_id)
        if message_id and not returned and (
            message_id in seen_ids or state.has_message_id(message_id)
        ):
            result.duplicate += 1
            out.detail(f"{prefix}: UID {uid} is a duplicate of {message_id}")
            if not dry_run:
                state.record(folder.name, uidvalidity, uid, message_id, None, "duplicate")
            continue

        if dry_run:
            result.new += 1
            if message_id:
                seen_ids.add(message_id)
            continue

        try:
            data = conn.fetch_message(uid)
        except ConnectionLost:
            raise
        except ImapError as exc:
            out.error(f"{prefix}: UID {uid}: {exc}")
            result.errors += 1
            continue

        path = storage.unique_path(target_dir / storage.message_filename(info.received, uid))
        storage.write_atomic(path, data)
        state.record(
            folder.name, uidvalidity, uid, message_id, str(path), "saved",
            received=info.received, summary=mailinfo.summarize(data),
        )
        result.new += 1
        out.detail(f"{prefix}: saved {path}")

    line = f"{prefix}: {format_counts(result)}"
    if result.new or result.duplicate or result.errors or result.spam:
        out.info(line)
    else:
        out.detail(line)
    return result
